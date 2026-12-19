# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""Read-only inventory search building blocks and the global-search provider.

The inventory list route and the cross-app global-search bar both need the same
core pipeline: load every item projection for a company, flatten it to the
schema-driven shape, strip fields the requesting role may not see, and match a
free-text query against the per-category searchable field sets. That pipeline
lives here as small composable phases so it exists exactly once.

The list route (celerp_inventory.routes.list_items) has list-only concerns the
global bar does not - status modes other than "all", contact holdings scope,
sold pricing, attribute facets, attr.* column filters, sku/barcode filters, the
low_stock semantic filter, user column sort, and value totals. Those stay in the
route and interleave between these phases; the phases below are the shared subset
both callers compose, so none of the load/flatten/visibility/q-match code is
duplicated.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.models.projections import Projection
from celerp.services.field_schema import get_effective_field_schema
from celerp.services.permissions import role_has_permission
from celerp.services.pricing import get_price_config
from celerp.services.units import read_company_units

from .routes import (
    _DEFAULT_NUMERIC_FIELDS,
    _DEFAULT_TEXT_FIELDS,
    QueryTerm,
    apply_item_visibility,
    best_exact_identifier,
    flatten_item,
    identifier_tier,
    match_reasons,
    matched_groups,
    parse_query,
    searchable_field_sets,
)


async def load_item_rows(
    session: AsyncSession, company_id
) -> list[Projection]:
    """Load every item projection for the company, once.

    This is the single dominant inventory read. Both the list route and the
    global-search provider load through here and then flatten the same rows, so
    a request never reads the full item projection set twice (which also kept
    the raw rows and the flattened result from drifting across two READ
    COMMITTED snapshots).
    """
    return (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
            )
        )
    ).scalars().all()


def without_deleted(result: list[dict]) -> list[dict]:
    """Every status the "all" mode shows: a deleted item appears only when asked for by
    its own status (lot_origin.DELETED)."""
    from celerp.services.lot_origin import DELETED

    return [r for r in result if str(r.get("status") or "").lower() != DELETED]


async def flatten_item_rows(
    session: AsyncSession, company_id, rows: list[Projection]
) -> list[dict]:
    """Flatten already-loaded item projections to the schema-driven shape, with
    location names, price config, and unit map applied.

    Takes the rows from `load_item_rows` rather than reloading them, so the
    caller keeps the raw projections available (holdings/sold scopes need them)
    while the flatten runs exactly once over the same snapshot. This is the
    pre-visibility shared front of the pipeline: no status, contact, or query
    filtering, so both callers start from an identical flattened set.
    """
    from celerp.models.company import Location

    loc_rows = (
        await session.execute(
            select(Location).where(Location.company_id == company_id)
        )
    ).scalars().all()
    loc_map = {str(r.id): r.name for r in loc_rows}

    price_config = await get_price_config(session, company_id)
    units = await read_company_units(session, company_id)
    unit_map = {u["name"]: u for u in units}
    return [
        flatten_item(
            r.state, r.entity_id,
            location_id=str(r.location_id) if r.location_id else None,
            location_name=loc_map.get(str(r.location_id)) if r.location_id else None,
            created_at=r.created_at,
            updated_at=r.updated_at,
            price_config=price_config,
            unit_map=unit_map,
        )
        for r in rows
    ]


async def strip_field_visibility(
    session: AsyncSession, company_id, role: str, result: list[dict]
) -> tuple[list[dict], dict[str, tuple[frozenset[str], frozenset[str]]]]:
    """Strip every item down to the fields the requesting role may see, per the
    item's own category schema, and return the searchable numeric/text field sets
    keyed by item id (used by the q-match phase).

    Cost keys are gated by view_inventory_costs; a draft's cost survives for a
    role that can author drafts (edit_inventory). Returns (stripped_result,
    item_field_sets). The per-category schema is resolved once per distinct
    category and cached.
    """
    from celerp.models.company import Company

    company = await session.get(Company, company_id)
    settings = (company.settings if company else {}) or {}
    can_see_costs = role_has_permission(settings, role, "view_inventory_costs")
    can_author_drafts = role_has_permission(settings, role, "edit_inventory")

    schema_cache: dict[str | None, tuple[list[dict], frozenset[str], frozenset[str]]] = {}

    async def _category_ctx(cat: str | None):
        if cat not in schema_cache:
            fs = await get_effective_field_schema(session, company_id, category=cat)
            num, txt = searchable_field_sets(fs)
            schema_cache[cat] = (fs, num, txt)
        return schema_cache[cat]

    item_field_sets: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    stripped: list[dict] = []
    for r in result:
        cat = r.get("category")
        fs, num, txt = await _category_ctx(cat)
        item_field_sets[r.get("id")] = (num, txt)
        # Fill the inventory_type default on the ALLOWED side of the visibility
        # boundary, mirroring the projection-time default so a legacy projection
        # missing the key still carries the real-or-default value for a role that
        # may see it. A restricted role has the key removed by the strip below.
        r.setdefault("inventory_type", "stocked")
        stripped.append(apply_item_visibility(
            [r], role, fs, can_see_costs, can_author_drafts=can_author_drafts,
        )[0])
    return stripped, item_field_sets


def parse_item_query(
    q: str, result: list[dict],
    item_field_sets: dict[str, tuple[frozenset[str], frozenset[str]]],
) -> list[list[QueryTerm]]:
    """Parse q once for the whole item set (parse_query): a `field:` prefix is a scope
    when any item's category knows that field or any visibility-stripped item carries
    it as an attribute, so every item reads the query with the same scopes."""
    numeric = frozenset(_DEFAULT_NUMERIC_FIELDS).union(*(n for n, _ in item_field_sets.values()))
    text = frozenset(_DEFAULT_TEXT_FIELDS).union(*(t for _, t in item_field_sets.values()))
    return parse_query(q, numeric, text, result)


def apply_query_match(
    result: list[dict], groups: list[list[QueryTerm]],
    item_field_sets: dict[str, tuple[frozenset[str], frozenset[str]]],
) -> list[dict]:
    """Keep only items matching the parsed query (parse_item_query) and attach each
    item's q_match and q_exact.

    Grammar: comma = OR groups (a named field carries to the groups after it), & = AND
    terms, lo-hi = numeric range, scoped identifier = whole value, bare number =
    numeric-exact OR text, else text substring (matched_groups). Each item is
    matched against its own category's numeric/text field sets, so a number-typed
    category field resolves and a text-typed one is not coerced. Reasons are computed
    over the visibility-stripped dict, so every cited field is one the role may see.
    q_match cites the first group that matched; q_exact names the identifier field of
    the item's best exact hit by a bare term of any group that matched
    (best_exact_identifier over the same evaluation), or None; apply_item_order ranks
    by it.
    """
    matched: list[dict] = []
    for r in result:
        num, txt = item_field_sets.get(
            r.get("id"), (_DEFAULT_NUMERIC_FIELDS, _DEFAULT_TEXT_FIELDS)
        )
        hit_groups = list(matched_groups(r, groups, num, txt))
        if hit_groups:
            r["q_match"] = [{"field": f, "match": m} for f, m in match_reasons(hit_groups[0])]
            r["q_exact"] = best_exact_identifier(r, hit_groups)
            matched.append(r)
    return matched


def default_order(result: list[dict]) -> None:
    """Order items most-recently-updated first, then name asc, then entity_id asc
    for stability. Two-pass: a stable name+id sub-sort, then a descending updated_at
    primary sort. Sorts in place.
    """
    result.sort(
        key=lambda item: (
            str(item.get("name") or "").lower(),
            str(item.get("entity_id") or ""),
        )
    )
    result.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)


def apply_item_order(
    result: list[dict], *,
    inventory_method: str | None,
    sort: str | None,
    direction: str,
    status: str | None,
) -> None:
    """Order the flattened item set exactly as the list route does, single-sourced
    so the global-search bar and the list stay in lockstep. Sorts in place.

    FEFO (when the company's inventory_method is "fefo"): available items float to
    the top by expires_at ascending, no-expiry last. An explicit user column sort
    wins for every status other than the available set; for the available set FEFO
    overrides it. With no user sort the default order applies (most-recently-updated
    first, then name asc, then entity_id asc); under FEFO it orders items that share
    an expiry date, so a search lists them the same way every time.

    Search ranking: unless a user column sort is in effect, exact identifier hits
    (q_exact, set by apply_query_match) rank in IDENTIFIER_TIERS order. Without FEFO
    they lead the default order. Under FEFO expiry stays the primary order and the
    tier only orders items that share an expiry date (or have none). A column the user
    chose to sort by always wins.
    """
    is_fefo = inventory_method == "fefo"
    user_sort = bool(sort) and (not is_fefo or status not in (None, "available", ""))
    if not user_sort:
        default_order(result)
        # Stable sorts: the FEFO sort below keeps this as its tie-break.
        result.sort(key=lambda item: identifier_tier(item.get("q_exact")))
    if is_fefo:
        def _fefo_key(item: dict):
            # Items without expiry float to the bottom; expired items sort first.
            return item.get("expires_at") or "9999-99-99"
        result.sort(key=_fefo_key)

    if user_sort:
        reverse = direction.lower() != "asc"

        def _sort_key(item: dict):
            v = item.get(sort)
            if v is None:
                # Nulls always last regardless of direction
                return (1, "")
            if isinstance(v, (int, float)):
                return (0, v)
            # ISO date/datetime strings sort correctly as strings
            return (0, str(v).lower())

        result.sort(key=_sort_key, reverse=reverse)


async def global_search(session, company_id, role, q, limit) -> dict:
    """Global-search bar contribution for inventory items (read-only).

    Reproduces the inventory list route's search behavior for the shared bar:
    status="all" (every status but deleted), the same flattened item shape, the same
    role-dependent field visibility, the same q grammar with q_match attachment,
    and the same ordering. Ordering honors the company's inventory_method so a
    FEFO company's global-search hits lead with the same soonest-expiring items
    the list shows; a non-FEFO company falls to the shared default order. It takes
    no request, no attribute filters, no facets, no holdings or sold scope, and no
    column sort - just the shared pipeline, capped at ``limit`` items.
    """
    from celerp.models.company import Company

    rows = await load_item_rows(session, company_id)
    result = without_deleted(await flatten_item_rows(session, company_id, rows))
    result, item_field_sets = await strip_field_visibility(
        session, company_id, role, result
    )
    if q:
        result = apply_query_match(result, parse_item_query(q, result, item_field_sets), item_field_sets)
    company = await session.get(Company, company_id)
    inventory_method = (company.settings or {}).get("inventory_method") if company else None
    apply_item_order(
        result,
        inventory_method=inventory_method,
        sort=None,
        direction="desc",
        status="all",
    )
    return {"items": result[:limit]}
