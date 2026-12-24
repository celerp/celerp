# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Kernel service: price list resolution and derived pricing.

Single source of truth for how a price list name maps to an item price. A price
list is either manual (per-item values stored under its ``<name>_price`` key) or
derived (a ``multiplier`` of the company's base price list, optionally rounded to
an increment). Derived values are computed when item state is flattened for
reading and are never stored per item.
"""
from __future__ import annotations

import uuid as _uuid
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.services.cost_visibility import COST_DERIVED_ITEM_KEYS, COST_ITEM_KEYS
from celerp.services.list_behavior import SUPPLIER_DOC_TYPES
from celerp.services.money import check_typed_amount, round_rate, to_decimal, to_float, to_stored_float, typed_float

# Price list names treated as cost (restricted to manager+ and never derivable).
COST_PRICE_LIST_NAMES: frozenset[str] = frozenset({"cost", "cost price", "landed", "landed cost"})

# The list every company starts pointing at, for both the default and the base list.
DEFAULT_PRICE_LIST_NAME: str = "Retail"

# The cost list: its price is the item's cost_price.
COST_PRICE_LIST_NAME: str = "Cost"

# The system's cost list: every company has it, whatever its stored lists hold (price_lists_in).
SYSTEM_COST_LIST: dict = {"name": COST_PRICE_LIST_NAME, "description": "Cost / landed price"}

# The price lists of a company that never saved its own, in the one default order.
PRICE_LISTS_FALLBACK: list[dict] = [
    {"name": DEFAULT_PRICE_LIST_NAME, "description": "Standard retail price"},
    {"name": "Wholesale", "description": "Wholesale / trade price"},
    SYSTEM_COST_LIST,
]

# Rounding increments offered by the settings UI; the API accepts any positive number.
ROUNDING_CHOICES: tuple[str, ...] = ("0.01", "0.05", "0.10", "0.50", "1", "5", "10")

# Ceiling for factors and rounding increments. Validation and the read path both evaluate
# through Decimal; unbounded values overflow its 28-digit context at read time, which would
# turn one bad config into a failure on every item read.
MAX_FACTOR: float = 1_000_000.0


def price_key(name: str) -> str:
    """The conventional item key for a price list name (``Retail`` -> ``retail_price``)."""
    return f"{name.lower()}_price"


PRICE_SUFFIXES = ("_price", "_price_total")
"""The key endings that make an item key a price."""


def is_price_item_key(key: str, price_lists: list[dict] = ()) -> bool:
    """True when writing *key* on an item sets a price: any ``*_price`` or ``*_price_total``
    key, the goods cost total or a cost it is derived from, or a raw price list name
    (stored_price reads it directly). Every item writer gates these keys on the
    set_inventory_prices permission."""
    return (
        key == "cost_total" or key in COST_DERIVED_ITEM_KEYS or key.endswith(PRICE_SUFFIXES)
        or any(key == pl.get("name") for pl in price_lists)
    )


def price_keys_in(values: dict, price_lists: list[dict] = ()) -> set[str]:
    """The price keys a write sets with a value: its own keys and those nested in
    ``attributes``, which the item read model lifts to the top level (so a price
    written inside ``attributes`` is a price). Every item writer gates this set, and
    each price in it is a new figure held to money's storage check (check_typed_amount):
    one past what the books store is refused (422) before anything is written."""
    nested = values.get("attributes")
    items = list(values.items()) + (list(nested.items()) if isinstance(nested, dict) else [])
    prices = [(k, v) for k, v in items if v is not None and is_price_item_key(k, price_lists)]
    for _, v in prices:
        check_typed_amount(v)
    return {k for k, _ in prices}


def line_price_list(doc_type: str | None, price_list: str | None) -> str:
    """The list a line added to a document is priced from: a supplier document prices at cost
    (resolve_price reads ``cost_price``), any other at the chosen list, else the default."""
    if doc_type in SUPPLIER_DOC_TYPES:
        return COST_PRICE_LIST_NAME
    return price_list or DEFAULT_PRICE_LIST_NAME


def is_cost_list_name(name: str) -> bool:
    return name.lower() in COST_PRICE_LIST_NAMES


def is_cost_price_type(price_type: str) -> bool:
    """True when a set_item_price price_type addresses the cost list, in either the
    primitive-key form (cost_price/cost_total) or a list-name-derived key (e.g.
    landed_price for a 'Landed' cost list)."""
    if price_type in COST_ITEM_KEYS:
        return True
    name = price_type[:-len("_price")] if price_type.endswith("_price") else price_type
    return is_cost_list_name(name)


def is_derived(pl: dict) -> bool:
    """A price list is derived when it carries a multiplier."""
    return pl.get("multiplier") is not None


def derived_price_keys(price_lists: list[dict]) -> set[str]:
    """Item keys that belong to derived lists (computed, never stored)."""
    return {price_key(pl.get("name", "")) for pl in price_lists if is_derived(pl)}


def resolve_price(item: dict, price_list: str) -> float:
    """Deterministic price lookup. No fallback chain.

    Checks the price list name directly on the item, then the conventional
    {name.lower()}_price key (e.g. "retail_price" for "Retail").
    Returns 0.0 if no price is found for this list (see stored_price).
    """
    val = stored_price(item, price_list)
    return 0.0 if val is None else val


def stored_price(item: dict, price_list: str) -> float | None:
    """The item's price on this list, or None when it has none. A non-numeric or
    non-finite stored value reads as missing; item state is not schema-validated,
    and one garbage value must not take down every read that prices items."""
    val = to_float(item.get(price_list), tolerant=True)
    if val is not None:
        return val
    return to_float(item.get(price_key(price_list)), tolerant=True)


def round_half_up_to_increment(value: float | Decimal, increment: float | None) -> Decimal:
    """Round to the nearest multiple of ``increment``, halves up. ``None`` leaves it unrounded."""
    if increment is None:
        return to_decimal(value)
    inc = to_decimal(increment)
    return (to_decimal(value) / inc).to_integral_value(rounding=ROUND_HALF_UP) * inc


def derived_price(base_value: float, pl: dict) -> Decimal:
    """Compute a derived list's value from the base value: multiplier, then rounding.

    A positive price never rounds to zero: when the increment is coarser than the raw
    value (a 5-increment on a 1.47 raw price), the result floors at one increment
    instead of pricing the item free.
    """
    raw = to_decimal(base_value) * to_decimal(pl["multiplier"])
    rounding = pl.get("rounding")
    if rounding is None:
        return raw
    rounded = round_half_up_to_increment(raw, rounding)
    if rounded == 0 and raw > 0:
        return to_decimal(rounding)
    return rounded


def inject_derived_prices(flat: dict, price_lists: list[dict], base_name: str, currency: str) -> dict:
    """Set every derived list's computed price on a flattened item dict.

    The formula always wins: stored leftovers under a derived list's keys (from before
    the list became derived) are overwritten or removed, so a derived list can never
    show a stale stored value. With no positive base value the keys are absent and the
    list reads as unpriced, like any other missing price.

    Every injected value obeys the rate ceiling (``round_rate``): a unit price must not
    carry more decimals than ``rate_dp(currency)``, or ``round(rate × qty)`` loses the
    ability to reconcile against entered totals. A value that collapses to zero at the
    ceiling, or any numeric failure from an invalid config, reads as unpriced for that
    list only. Cost lists and the base list are never overwritten. Mutates and returns
    ``flat``.
    """
    base_value = resolve_price(flat, base_name)
    for pl in price_lists:
        if not is_derived(pl):
            continue
        name = pl.get("name", "")
        if is_cost_list_name(name) or name == base_name:
            # Never overwrite cost (it comes from purchases and recipes) or the base's own
            # key, even when an invalid config reaches storage through an unvalidated door.
            continue
        flat.pop(name, None)
        value = 0.0
        if base_value > 0:
            try:
                value = to_stored_float(round_rate(derived_price(base_value, pl), currency))
            except (ArithmeticError, TypeError, ValueError, HTTPException):
                # A config the validator would reject (overflow-sized factor, junk types)
                # must degrade to "unpriced" per list, never fail the whole item read.
                value = 0.0
        if value > 0:
            flat[price_key(name)] = value
        else:
            flat.pop(price_key(name), None)
    return flat


def validate_price_lists(price_lists: list[dict], base_name: str, base_explicit: bool = True) -> dict | None:
    """First rule violation in a price-lists config as a catalog refusal, else None.

    ``base_explicit`` is False when the base name is only the unconfigured fallback; the
    base-must-exist rule then binds only once a list actually derives from it, so a company
    that renamed the fallback list long ago can still edit its manual lists freely.
    """

    def _valid_factor(v) -> bool:
        # Bool would pass float() but detonate as Decimal("True") at read time; the read
        # path evaluates through Decimal, so the gate must be at least as strict as it.
        f = to_float(v, tolerant=True)
        return f is not None and 0 < f <= MAX_FACTOR

    names = [str(pl.get("name", "")).strip() for pl in price_lists]
    if any(not n for n in names):
        return catalog_refusal("company.err_price_list_name_empty")
    lowered = [n.lower() for n in names]
    duplicates = sorted({n for n in lowered if lowered.count(n) > 1})
    if duplicates:
        return catalog_refusal("company.err_price_list_name_taken", name=duplicates[0])
    for pl, name in zip(price_lists, names):
        multiplier = pl.get("multiplier")
        rounding = pl.get("rounding")
        if multiplier is not None:
            if not _valid_factor(multiplier):
                return catalog_refusal("company.err_price_list_factor", name=name, max=f"{MAX_FACTOR:,.0f}")
            if is_cost_list_name(name):
                return catalog_refusal("company.err_price_list_cost_derived", name=name)
            if name == base_name:
                return catalog_refusal("company.err_price_list_base_factor", name=name)
        if rounding is not None:
            if multiplier is None:
                return catalog_refusal("company.err_price_list_rounding_needs_factor", name=name)
            if not _valid_factor(rounding):
                return catalog_refusal("company.err_price_list_rounding", name=name, max=f"{MAX_FACTOR:,.0f}")
        if not isinstance(pl.get("prices_include_tax", False), bool):
            return catalog_refusal("tax.err_prices_include_tax_flag")
    if base_name not in names and (base_explicit or any(is_derived(pl) for pl in price_lists)):
        return catalog_refusal("company.err_price_list_missing", name=base_name)
    return None


def new_cost_name_error(price_lists: list[dict], stored_price_lists: list[dict]) -> dict | None:
    """Reject cost-family names that were not already present in the stored config.

    Renaming a sell list to e.g. "landed cost" would silently convert it into a
    manager-restricted system column and hide it from the settings table; the cost
    list is managed by the system, not created through this surface.
    """
    stored_cost = {
        str(pl.get("name", "")).strip().lower()
        for pl in stored_price_lists
        if is_cost_list_name(str(pl.get("name", "")).strip())
    }
    for pl in price_lists:
        name = str(pl.get("name", "")).strip()
        if is_cost_list_name(name) and name.lower() not in stored_cost:
            return catalog_refusal("company.err_price_list_cost_name", name=name)
    return None


def price_config_error(price_lists: list[dict], explicit_base: str | None,
                       stored_price_lists: list[dict]) -> dict | None:
    """The full write gate for a price-lists config: structural validation plus the
    reserved-cost-name rule. Every door that stores price config must call this, so the
    two checks can never drift apart between endpoints."""
    return validate_price_lists(
        price_lists,
        explicit_base or DEFAULT_PRICE_LIST_NAME,
        base_explicit=explicit_base is not None,
    ) or new_cost_name_error(price_lists, stored_price_lists)


# A price list's numeric settings: its factor on the base list and the step its prices round to.
PRICE_FACTOR_KEYS = ("multiplier", "rounding")


def normalized_price_lists(price_lists: list[dict]) -> list[dict]:
    """Canonicalize a submitted config before it is judged: factors and rounding are kept as
    typed (money.typed_float: text read by money's one reader, a JSON number as its token read),
    or refused naming the figure when a float would change it, so the config price_config_error
    judges is the one stored and the read path never re-parses text. A value that is no number
    is kept as sent, so validation still refuses it. money.to_float(..., tolerant=True) stays the reader of what is
    already stored."""
    out = []
    for pl in price_lists:
        pl = dict(pl)
        for key in PRICE_FACTOR_KEYS:
            value = pl.get(key)
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                continue
            number = to_decimal(value, tolerant=True)
            if number is not None:
                pl[key] = typed_float(number)
        out.append(pl)
    return out


def price_list_includes_tax(price_lists: list[dict], name: str) -> bool:
    """Whether the price list *name* holds prices that include tax: a document on it starts
    with ``prices_include_tax`` on. False for a list it does not hold."""
    return any(pl.get("name") == name and pl.get("prices_include_tax") is True for pl in price_lists)


def price_lists_in(settings: dict) -> list[dict]:
    """The company's price lists from its settings, or the fallback lists, always holding a
    cost list: one stored without it (an older copy, an import) gets the system's, which the
    next save of the lists stores. A copy, so a caller may change it."""
    lists = [dict(pl) for pl in settings.get("price_lists") or PRICE_LISTS_FALLBACK]
    if not any(is_cost_list_name(str(pl.get("name", "")).strip()) for pl in lists):
        lists.append(dict(SYSTEM_COST_LIST))
    return lists


async def get_price_config(session: AsyncSession, company_id) -> tuple[list[dict], str, str]:
    """The company's ``(price_lists, base_price_list, currency)`` in one settings read.

    An id that cannot reference a company row resolves to the same fallback config as a
    missing company: no derived lists, default base, USD.
    """
    from celerp.models.company import Company

    if isinstance(company_id, str):
        try:
            company_id = _uuid.UUID(company_id)
        except ValueError:
            return PRICE_LISTS_FALLBACK, DEFAULT_PRICE_LIST_NAME, "USD"
    co = await session.get(Company, company_id)
    settings = (co.settings if co else {}) or {}
    price_lists = price_lists_in(settings)
    base_name = settings.get("base_price_list") or DEFAULT_PRICE_LIST_NAME
    currency = settings.get("currency") or "USD"
    return price_lists, base_name, currency
