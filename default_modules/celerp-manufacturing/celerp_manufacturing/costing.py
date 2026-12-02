# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Recipe cost roll-up.

Pure functions — no DB. Callers inject a ``lookup(item_id) -> item_state`` resolver
so the logic is fully unit-testable and stays free of I/O. A manufactured item's
*standard* unit cost is derived from its components' unit costs + labor + overhead,
recursively for nested sub-assemblies.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Callable

from celerp.services.money import money_total, round_money, round_rate, to_decimal, to_stored_float, to_float
from celerp_inventory.services import goods_cost_known

MAX_RECIPE_DEPTH = 32

ItemLookup = Callable[[str], dict | None]


class RecipeError(ValueError):
    """Raised on a cyclic or too-deeply-nested recipe graph, or one that cannot make anything.

    ``str()`` is the English text; ``detail`` is what a route refuses with, keyed as
    ``mfg.<key>`` with ``params`` so the UI says it in the user's language."""

    def __init__(self, message: str, key: str, /, **params) -> None:
        super().__init__(message)
        self.detail = {"message": message, "message_key": f"mfg.{key}", "params": params}


THIS_PRODUCT = {"message": "This product", "message_key": "mfg.this_product", "params": {}}


def product_name(item_state: dict | None) -> str | dict:
    """A product as the user knows it in a refusal: its SKU, or "This product" when it has none."""
    return (item_state or {}).get("sku") or THIS_PRODUCT


def english_name(name: str | dict) -> str:
    return name["message"] if isinstance(name, dict) else name


def too_deep() -> RecipeError:
    return RecipeError(f"Sub-assemblies are nested more than {MAX_RECIPE_DEPTH} levels deep", "recipe_too_deep",
                       depth=MAX_RECIPE_DEPTH)


def used_in_itself(item_state: dict | None) -> RecipeError:
    name = product_name(item_state)
    return RecipeError(f"{english_name(name)} is used in its own recipe, directly or through a sub-assembly",
                       "recipe_cycle", product=name)


def output_quantity(recipe: dict) -> float:
    """Units one batch of ``recipe`` yields; 1 when it does not say.

    A recipe an older release stored with nothing or less as its output is still kept as
    written, but nothing new is costed or made from it until it is corrected."""
    stated = recipe.get("output_qty")
    qty = 1.0 if stated is None else to_float(stated)
    if not qty > 0:
        raise RecipeError("A recipe's output quantity must be greater than zero", "output_quantity")
    return qty


def component_quantity(comp: dict, lookup: ItemLookup) -> float:
    """How much of one component a batch uses; refused when it is nothing or less, the same
    rule a recipe is saved under (see ``output_quantity``). The refusal names the component by
    its SKU, from ``lookup`` when an older recipe did not store it."""
    qty = float(comp.get("quantity") or 0)
    if not qty > 0:
        sku = comp.get("sku") or (lookup(comp.get("item_id")) or {}).get("sku")
        if not sku:
            raise RecipeError("A component's quantity must be greater than zero", "component_quantity_unnamed")
        raise RecipeError(f"Component {sku} quantity must be greater than zero", "component_quantity", sku=sku)
    return qty


def _labor_line_cost(line: dict) -> Decimal:
    """A labor line is either a flat fixed amount or hours × rate, exact."""
    if (line.get("kind") or "hourly") == "fixed":
        return to_decimal(line.get("amount"))
    return to_decimal(line.get("hours")) * to_decimal(line.get("rate"))


def _leaf_unit_cost(item_state: dict) -> Decimal | None:
    """Unit cost of a non-manufactured (raw / purchased) item, from its lot value.

    cost_total is the canonical lot cost; unit = total / qty, else the unit cost a lot without
    stock keeps. An item whose goods cost is not known (no cost, or of unknown goods cost) has
    no unit cost (None), and neither has a recipe using it: unknown is never read as 0.
    """
    if not goods_cost_known(item_state):
        return None
    cost_total = item_state.get("cost_total")
    qty = to_decimal(item_state.get("quantity"))
    if cost_total is not None and qty:
        return to_decimal(cost_total) / qty
    cost_price = item_state.get("cost_price")
    return to_decimal(cost_price) if cost_price is not None else None


def unit_cost(item_state: dict | None, lookup: ItemLookup, *, currency: str = "USD", _path: frozenset[str] = frozenset(), _depth: int = 0) -> float | None:
    """Standard unit cost of an item: its rolled recipe cost if manufacturable, else its leaf
    cost; None when it is not known."""
    state = item_state or {}
    recipe = state.get("recipe")
    if not recipe or not recipe.get("components"):
        return _leaf_unit_cost(state)
    return roll_up_cost(recipe, lookup, currency=currency, _path=_path, _depth=_depth)["unit_cost"]


def roll_up_cost(recipe: dict, lookup: ItemLookup, *, currency: str = "USD", _path: frozenset[str] = frozenset(), _depth: int = 0) -> dict:
    """Roll up a recipe into a cost breakdown.

    Returns ``{materials_cost, labor_cost, overhead_cost, unit_cost}``. The *_cost fields are money
    AMOUNTS (currency precision); unit_cost is a RATE (per-output-unit, carries rate precision so it
    reconciles when multiplied back by output qty). A component whose unit cost is not known has
    no unit or line cost, and the materials cost and unit cost are then None too. Internal sums stay unrounded; only outputs round
    (round-once). Raises RecipeError on a cycle or nesting beyond MAX_RECIPE_DEPTH.
    """
    if _depth > MAX_RECIPE_DEPTH:
        raise too_deep()

    materials: Decimal | None = Decimal(0)
    for comp in recipe.get("components", []):
        cid = comp["item_id"]
        if cid in _path:
            raise used_in_itself(lookup(cid))
        child_cost = unit_cost(lookup(cid), lookup, currency=currency, _path=_path | {cid}, _depth=_depth + 1)
        qty = component_quantity(comp, lookup)
        if child_cost is None:
            comp["unit_cost"] = comp["line_cost"] = None
            materials = None
            continue
        line = to_decimal(qty) * to_decimal(child_cost)
        # Annotate the line in-place so the UI can show each component's catalog unit cost (a rate)
        # and extended cost (an amount) without re-deriving any cost logic (single source = this module).
        comp["unit_cost"] = to_stored_float(round_rate(child_cost, currency), what="field.unit_cost")
        comp["line_cost"] = to_stored_float(round_money(line, currency), what="field.cost_total")
        if materials is not None:
            materials = money_total((materials, line))

    labor = money_total(_labor_line_cost(l) for l in recipe.get("labor", []))
    overhead = money_total(o.get("amount") for o in recipe.get("overhead", []))
    output_qty = output_quantity(recipe)
    total = None if materials is None else materials + labor + overhead
    # Extras carry their cost share of the batch on their own line; the product the rest.
    main_share = to_decimal(100)
    for line in recipe.get("also_produces") or []:
        share = to_decimal(line.get("cost_share") or 0)
        main_share -= share
        line["unit_cost"] = None if total is None else to_stored_float(round_rate(
            total * share / 100 / to_decimal(line["quantity"]), currency), what="field.unit_cost")
    return {
        "materials_cost": None if materials is None else to_stored_float(round_money(materials, currency),
                                                                          what="field.materials_cost"),
        "labor_cost": to_stored_float(round_money(labor, currency), what="field.labor_cost"),
        "overhead_cost": to_stored_float(round_money(overhead, currency), what="field.overhead_cost"),
        "unit_cost": None if total is None else to_stored_float(
            round_rate(total * main_share / 100 / to_decimal(output_qty), currency), what="field.unit_cost"),
    }


def labor_hours(recipe: dict, hours_per_day: float = 8.0) -> float:
    """Total labor HOURS for one batch (output_qty units) of a recipe.

    Hourly lines contribute their hours; daily lines convert days -> hours via hours_per_day;
    fixed lines are a flat cost with no time and contribute 0 hours.
    """
    total = 0.0
    for line in recipe.get("labor", []) or []:
        kind = (line.get("kind") or "hourly")
        if kind == "fixed":
            continue
        hours = float(line.get("hours") or 0)
        if kind == "daily":
            hours *= float(hours_per_day or 0)
        total += hours
    return total


def where_used(target_id: str, deps: dict[str, set[str]]) -> set[str]:
    """Implosion: every item whose recipe references ``target_id`` directly or transitively.

    ``deps`` maps item_id -> set of the item_ids it directly uses as components. Returns the
    set of ancestor item_ids (the items to re-cost when ``target_id``'s cost changes). Cycle-safe.
    Inverse of the explosion done by roll_up_cost — used for mark-to-market re-costing.
    """
    reverse: dict[str, set[str]] = {}
    for parent, comps in deps.items():
        for comp in comps:
            reverse.setdefault(comp, set()).add(parent)
    ancestors: set[str] = set()
    stack = [target_id]
    while stack:
        cur = stack.pop()
        for parent in reverse.get(cur, ()):
            if parent not in ancestors:
                ancestors.add(parent)
                stack.append(parent)
    return ancestors
