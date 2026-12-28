# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""celerp-manufacturing API routes.

Registered into the FastAPI app by the module loader via setup_api_routes().
All routes are mounted under /manufacturing (set in PLUGIN_MANIFEST or by the
loader's register_api_routes calling setup_api_routes with the app directly).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.db import get_session
from celerp.events.engine import emit_event, find_event_by_idempotency, request_fingerprint
from celerp.events.schemas import (
    _WORKFLOW_TIME_UNITS,
    CoProductSpec,
    RecipeSpec,
    WorkflowSpec,
    workflow_step_minutes,
)
from celerp.models.company import Company, Location, WorkCenter
from celerp.importers.results import BatchImportResult, failure_reason, keyed_reason, record_refused, row_refusal
from celerp.models.projections import Projection
from celerp.notifications import service as notif_svc
from celerp.services import migrations
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.company_lock import lock_company, lock_projections
from celerp.services.fulfill import outstanding_physical_lines
from celerp.services.journal_accounts import UnbalancedJournalEntry
from celerp.services.lot_origin import refuse_deleted, refuse_draft
from celerp.services.goods_cost import lot_label, negative_cost_error
from celerp.services.record_quantities import INCOMPLETE_RUN_STATUSES, outputs_to_receive
from celerp.services.permissions import locked_authority, require_permission
from celerp.services.units import build_unit_map, get_company_units, plain_number, unit_decimals
from celerp.schemas.numbers import FiniteFloat
from ui.i18n import t
from celerp_inventory.projections import is_manufacturable
from celerp_inventory.services import replaced_price

from .costing import RecipeError, labor_hours, output_quantity, roll_up_cost, where_used

# Default hours-per-day for converting daily labor lines into the est-hours column.
# Set per work center; the company's default center supplies the value.
DEFAULT_HOURS_PER_DAY = 8.0
from .expansion import expand_recipe, explode_demand, for_product, mfg_idem_key, output_line
from . import movements
from .labor import apply_labor_providers
from .search import search_orders
from celerp.services.account_roles import current_settings
from celerp.services.money import books_currency, round_money, round_rate, to_decimal, to_float

# Every endpoint, reads included, requires manage_manufacturing: work orders carry costs.
router = APIRouter(
    prefix="/manufacturing",
    dependencies=[Depends(get_current_user), require_permission("manage_manufacturing")],
    tags=["manufacturing"],
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class MfgInput(BaseModel):
    # Refused unless more than nothing where it is used: by the door that writes a run
    # (_emit_order_created) and by issue and return (movements).
    item_id: str
    quantity: FiniteFloat


class MfgOrderCreate(BaseModel):
    # A run makes `quantity` of one product, `output_item_id`; what it expects to make is taken
    # from that product. `also_produces` lists what else it yields ([] for nothing); left out,
    # the product recipe's extras are scaled to the run. Fields it does not know, such as a
    # list of outputs, are refused.
    model_config = ConfigDict(extra="forbid")

    description: str
    order_type: str = "assembly"
    inputs: list[MfgInput] = Field(default_factory=list)
    output_item_id: str | None = None
    quantity: FiniteFloat = 1.0
    location_id: str | None = None
    assigned_to: str | None = None
    due_date: str | None = None
    estimated_cost: FiniteFloat | None = None
    notes: str | None = None
    also_produces: list[CoProductSpec] | None = None
    idempotency_key: str | None = None


def _request_of(payload: MfgOrderCreate) -> dict:
    """What a creation request asked for, as its key remembers it. A request that leaves out
    ``also_produces`` reads as it did before runs had extras, so its key still matches."""
    return payload.model_dump(exclude={"idempotency_key", *(() if payload.also_produces is not None
                                                            else ("also_produces",))})


class ScheduleBody(BaseModel):
    # Phase-A scheduling. Each field is optional; only the keys present are written (a blank
    # string clears that field). priority is a free label (e.g. low / normal / high / urgent).
    due_date: str | None = None
    planned_start: str | None = None
    priority: str | None = None
    idempotency_key: str | None = None


class IssueBody(BaseModel):
    # Components to issue from stock into a run. Omit `items` to issue everything still outstanding.
    items: list[MfgInput] | None = None
    idempotency_key: str | None = None


class ReturnBody(BaseModel):
    # Components to return from a run to their lots. Omit `items` to return everything issued.
    items: list[MfgInput] | None = None
    idempotency_key: str | None = None


class UndoReceiptBody(BaseModel):
    lot_item_id: str
    idempotency_key: str | None = None


class KeyBody(BaseModel):
    idempotency_key: str | None = None


class ReceiveBody(BaseModel):
    # Finished-goods quantity to receive. Omit `quantity` to receive everything still outstanding.
    quantity: FiniteFloat | None = None
    idempotency_key: str | None = None


class WasteItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str
    quantity: FiniteFloat = Field(gt=0)


class ExtraYield(MfgInput):
    # How much of one of the run's extras Complete receives. 0 finishes without it; a negative
    # quantity, or an item the run does not yield, is refused by complete (movements), which
    # names the item.
    model_config = ConfigDict(extra="forbid")


class CompleteBody(BaseModel):
    # What a run made is what was received from it; a declared yield of the product is refused,
    # not ignored.
    # Waste names each component and how much of it was wasted; waste_quantity (in waste_unit)
    # is the shorthand for a run with one component. also_produces says how much of each extra
    # is received now; left out, each extra still to come is received.
    model_config = ConfigDict(extra="forbid")

    also_produces: list[ExtraYield] | None = None
    waste_items: list[WasteItem] | None = None
    waste_quantity: FiniteFloat | None = Field(default=None, ge=0)
    waste_unit: str | None = None
    waste_reason: str | None = None
    labor_hours: FiniteFloat | None = None
    idempotency_key: str | None = None


class ReconcileValue(BaseModel):
    item_id: str
    value: FiniteFloat


class ReconcileBody(BaseModel):
    # The value of each component still in a run needing reconciliation, and the account it comes off.
    model_config = ConfigDict(extra="forbid")

    components: list[ReconcileValue]
    account: str | None = None
    idempotency_key: str | None = None


class RepairOutputBody(BaseModel):
    # The product an older run makes, when it names none. Omit it to only discard what an
    # older release recorded as received without making a lot.
    model_config = ConfigDict(extra="forbid")

    output_item_id: str | None = None
    idempotency_key: str | None = None


class CancelBody(BaseModel):
    reason: str | None = None
    idempotency_key: str | None = None


class MfgImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None


class MfgBatchImportRequest(BaseModel):
    records: list[MfgImportRecord] = Field(..., max_length=500)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _get_order(session: AsyncSession, company_id, order_id: str) -> Projection:
    row = await session.get(Projection, {"company_id": company_id, "entity_id": order_id})
    if row is None or row.entity_type != "mfg_order":
        raise HTTPException(status_code=404, detail=t("manufacturing.err_run_not_found"))
    return row


def _order_item_ids(data: dict) -> list[str]:
    """Every item a new run names: its components, the product it makes and the extras the
    request lists (the lines themselves are checked when the run is written)."""
    inputs = data.get("inputs", [])
    if not isinstance(inputs, list):
        raise HTTPException(status_code=422, detail=catalog_refusal("manufacturing.err_inputs_not_list"))
    ids = []
    for line in inputs:
        item_id = line.get("item_id") if isinstance(line, dict) else None
        if not isinstance(item_id, str) or not item_id:
            raise HTTPException(status_code=422, detail=catalog_refusal("manufacturing.err_component_no_item"))
        ids.append(item_id)
    output = data.get("output_item_id")
    if not isinstance(output, str) or not output:
        raise HTTPException(status_code=422, detail=catalog_refusal("manufacturing.err_output_required"))
    extras = [line.get("item_id") for line in data.get("also_produces") or [] if isinstance(line, dict)]
    return [*ids, output, *(i for i in extras if isinstance(i, str) and i)]


async def _run_extras(session: AsyncSession, company_id, data: dict, quantity: float,
                      rows: dict[str, Projection]) -> list[dict]:
    """What else a new run yields beside its product: the lines the request lists ([] for
    nothing), else the product recipe's extras scaled to the run and rounded to each item's
    unit (a line that rounds to nothing is left out). Every line is checked as a recipe's is,
    and its item locked, so it names a live stocked item that is neither the product nor a
    component."""
    product = rows[data["output_item_id"]].state or {}
    sent = data.get("also_produces")
    recipe = product.get("recipe") or {}
    lines = [{"item_id": x["item_id"], "quantity": float(x["quantity"]), "cost_share": to_float(x.get("cost_share") or 0)}
             for x in (sent if sent is not None else recipe.get("also_produces") or [])]
    if not lines:
        return []
    rows = {**rows, **await lock_projections(session, company_id, [x["item_id"] for x in lines if x["item_id"] not in rows])}
    if sent is None:
        unit_map = build_unit_map(await get_company_units(session, company_id))
        per_batch = Decimal(str(quantity)) / Decimal(str(float(recipe.get("output_qty") or 1)))
        for x in lines:
            decimals = unit_decimals((getattr(rows.get(x["item_id"]), "state", None) or {}).get("sell_by"), unit_map)
            x["quantity"] = float((Decimal(str(x["quantity"])) * per_batch).quantize(
                Decimal(10) ** -(6 if decimals is None else decimals), rounding=ROUND_HALF_UP))
        lines = [x for x in lines if x["quantity"] > 0]
    await movements.require_valid_extras(session, company_id, lines, data["output_item_id"],
                                         [i["item_id"] for i in data.get("inputs") or []])
    await movements.require_unit_precision(session, company_id, [
        (rows[x["item_id"]].state or {}, x["quantity"]) for x in lines])
    return [{"item_id": x["item_id"], "sku": x["sku"], "name": (rows[x["item_id"]].state or {}).get("name", ""),
             "unit": x["unit"], "quantity": x["quantity"], "cost_share": x["cost_share"]} for x in lines]


async def _created_before(session: AsyncSession, company_id, key: str, fingerprint: str):
    """The run a creation key already made for this same request, or None when the key is new.
    A key that made something else, or a run from a different request, is refused."""
    stored = await find_event_by_idempotency(session, company_id, key)
    if stored is not None and (stored.event_type != "mfg.order.created"
                               or (stored.metadata_ or {}).get("request") != fingerprint):
        raise movements.refuse(409, "key_reused_run", "This request key was already used for a different run. "
                               "Send the request again without reusing the key.")
    return stored


async def _recipe_inputs(session: AsyncSession, company_id, item_state: dict, qty: float) -> list[dict]:
    """The components a run making ``qty`` of a product uses, from its recipe; a recipe that
    cannot make anything is refused with the reason, naming the product and the component."""
    ids = {c.get("item_id") for c in ((item_state or {}).get("recipe") or {}).get("components") or []} - {None}
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == company_id, Projection.entity_id.in_(ids)))).all() if ids else []
    try:
        return expand_recipe(item_state, qty, dict(rows).get)
    except RecipeError as exc:
        raise HTTPException(status_code=422, detail=for_product(item_state, exc).detail)


async def _emit_order_created(session: AsyncSession, company_id, order_id: str, data: dict, *, quantity: float,
                              request: dict, actor_id, idempotency_key: str | None, location_id=None,
                              source: str = "api", metadata_: dict | None = None,
                              locked: dict[str, Projection] | None = None):
    """The one way a new run is written, by every door that creates one.

    A run makes ``quantity`` of one product, ``data["output_item_id"]``, and the extras in
    ``data["also_produces"]`` beside it, from the components in ``data["inputs"]``; what it expects to make is taken from the product. Every item it
    names must be a stocked item or component of this company, so a run never stores an item
    that does not exist or one production cannot move. The items are locked first
    (``locked`` when the caller already locked them), so a Delete of one either finishes
    before the run is checked, and the run is refused, or waits until the run is saved.

    ``request`` is what the caller asked for. A key sent again with the same request returns
    the run it first created; sent with a different request it is refused."""
    await lock_company(session, company_id)
    key = f"mfg:created:{idempotency_key or uuid.uuid4().hex}"
    fingerprint = request_fingerprint(request)
    stored = await _created_before(session, company_id, key, fingerprint)
    if stored is not None:
        return stored
    if not quantity > 0:
        raise HTTPException(status_code=422, detail=catalog_refusal("manufacturing.err_quantity_not_positive"))
    # Each line is checked as sent: a component listed twice is one component needing both
    # amounts (the run's projection adds them), so a negative line cannot hide inside a total.
    if any(not float(i.get("quantity") or 0) > 0 for i in data.get("inputs") or []):
        raise movements.refuse(422, "input_quantity", "Each component a run uses needs a quantity greater than zero.")
    ids = _order_item_ids(data)
    rows = locked if locked is not None else await lock_projections(session, company_id, ids)
    for item_id in ids:
        row = rows.get(item_id)
        if row is None or row.entity_type != "item":
            raise HTTPException(status_code=422, detail=catalog_refusal("manufacturing.err_item_unknown"))
        movements.require_stock(row.state or {}, item_id)
        if item_id == data["output_item_id"]:
            refuse_deleted(row.state or {}, item_id)
        else:
            movements.require_not_deleted(row.state or {}, item_id)
    await movements.require_unit_precision(session, company_id, [
        (rows[data["output_item_id"]].state or {}, quantity),
        *((rows[i["item_id"]].state or {}, float(i["quantity"])) for i in data.get("inputs") or [])])
    extras = await _run_extras(session, company_id, data, quantity, rows)
    data = {k: v for k, v in data.items() if k != "also_produces"}
    data = {**data, "expected_outputs": [output_line(rows[data["output_item_id"]].state or {}, quantity)],
            **({"also_produces": extras} if extras else {})}
    return await emit_event(
        session, company_id=company_id, entity_id=order_id, entity_type="mfg_order",
        event_type="mfg.order.created", data=data, actor_id=actor_id, location_id=location_id,
        source=source, idempotency_key=key, metadata_={**(metadata_ or {}), "request": fingerprint},
    )


async def _load_recipe_graph(session: AsyncSession, company_id, root_id: str, root_state: dict) -> tuple[dict[str, dict], list[str]]:
    """Load every item referenced (transitively) by ``root_state``'s recipe into a
    lookup dict, so the pure cost roll-up can resolve nested sub-assemblies offline.

    Returns ``(graph, missing)`` where graph maps entity_id -> item state (the root is
    keyed by root_id with its *new* recipe already overlaid) and missing lists any
    referenced item_id that does not resolve to an item in this company.

    Each level of the graph is locked as it is read (the caller holds the company lock), so a
    Delete of any item it names either finished before, and the item is missing, or waits
    until the caller commits.
    """
    graph: dict[str, dict] = {root_id: root_state}
    missing: list[str] = []
    seen: set[str] = {root_id}
    level = {c.get("item_id") for c in (root_state.get("recipe") or {}).get("components", [])} - seen
    while level:
        seen |= level
        rows = await lock_projections(session, company_id, level)
        following: set[str] = set()
        for cid in level:
            row = rows.get(cid)
            if row is None or row.entity_type != "item":
                missing.append(cid)
                continue
            graph[cid] = row.state
            following.update(c.get("item_id") for c in (row.state.get("recipe") or {}).get("components", []))
        level = {c for c in following if c} - seen
    return graph, missing


# ---------------------------------------------------------------------------
# Recipe endpoints (the manufacturing recipe attached to an inventory item)
# ---------------------------------------------------------------------------

@router.put("/items/{item_id}/recipe", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Set the recipe of an item, the materials and quantities it is made from.")
async def set_item_recipe(
    item_id: str,
    payload: RecipeSpec,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set (full-replace) the manufacturing recipe on an inventory item.

    Validates components, rolls the standard cost up from current component costs,
    and emits ``item.recipe.set``. Hard errors (422) on self-reference, unknown
    component SKUs, items that are not stock, deleted items, items merged into another, recipe cycles,
    and extras (also_produces) that are the product or a component, listed twice, or whose
    cost shares do not leave the product some of the value. Per GDR, validation lives
    at the function level. The company lock is taken before anything is read, so the items
    the recipe names are checked and saved in one step that a Delete cannot come between.
    """
    extra_ids = [line.item_id for line in payload.also_produces]
    item = (await lock_projections(session, company_id, [item_id, *extra_ids])).get(item_id)
    if item is None or item.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("manufacturing.err_item_not_found"))
    movements.require_stock(item.state or {}, item_id)

    recipe = payload.model_dump()
    if not recipe["also_produces"]:
        del recipe["also_produces"]  # a recipe with no extras is stored as before they existed
    if any(c.get("item_id") == item_id for c in recipe["components"]):
        raise HTTPException(status_code=422, detail=t("manufacturing.err_component_is_self"))

    # Merge any auto-labor from registered providers (the future-module seam; no-op in v1).
    recipe["labor"] = apply_labor_providers(recipe["components"], recipe.get("labor", []))

    root_state = {**item.state, "recipe": recipe}
    graph, missing = await _load_recipe_graph(session, company_id, item_id, root_state)
    if missing:
        raise HTTPException(status_code=422, detail=t("manufacturing.err_components_missing",
                                                      items=", ".join(sorted(set(missing)))))

    # The component unit is not free text — it is the component item's own sell unit.
    for comp in recipe["components"]:
        cstate = graph.get(comp.get("item_id")) or {}
        movements.require_stock(cstate, comp.get("item_id"))
        movements.require_not_deleted(cstate, comp.get("item_id"))
        await movements.require_not_merged(session, company_id, cstate, comp.get("item_id"))
        comp["unit"] = cstate.get("sell_by") or cstate.get("unit") or comp.get("unit")
        comp["sku"] = cstate.get("sku") or comp.get("sku")
    await movements.require_valid_extras(session, company_id, recipe.get("also_produces", []), item_id,
                                         [c.get("item_id") for c in recipe["components"]])

    try:
        breakdown = roll_up_cost(recipe, graph.get, _path=frozenset({item_id}))
    except RecipeError as exc:
        raise HTTPException(status_code=422, detail=exc.detail)
    recipe.update(breakdown)
    refusal = negative_cost_error(lot_label(item.state, item_id), recipe.get("unit_cost"))
    if refusal:
        raise HTTPException(status_code=422, detail=refusal)

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=item_id,
        entity_type="item",
        event_type="item.recipe.set",
        data={"recipe": recipe},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await _apply_standard_cost(session, company_id, user, item_id, item.state, recipe)
    # Editing this recipe changes its cost, so cascade to anything that uses it (mark-to-market).
    await _recost_dependents_of(session, company_id, user, item_id)
    await session.commit()
    return {"event_id": entry.id, "recipe": recipe}


# ---------------------------------------------------------------------------
# Production workflow endpoints (the ordered build steps attached to an item)
# ---------------------------------------------------------------------------

@router.put("/items/{item_id}/workflow", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Set the production steps of an item.")
async def set_item_workflow(
    item_id: str,
    payload: WorkflowSpec,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set (full-replace) the production workflow on an inventory item.

    The workflow is the shop-floor build sequence — independent of the costing
    recipe. We validate at the function level (GDR), assign a stable id to any
    new step, and normalize each step's elapsed time to canonical minutes so the
    stored data is always single-unit. Emits ``item.workflow.set``; the inventory
    projection stores it verbatim.
    """
    item = await session.get(Projection, {"company_id": company_id, "entity_id": item_id})
    if item is None or item.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("manufacturing.err_item_not_found"))

    file_ids = {f.get("id") for f in (item.state.get("files") or [])}
    steps = []
    for step in payload.steps:
        if step.time_unit not in _WORKFLOW_TIME_UNITS:
            raise HTTPException(
                status_code=422,
                detail=t("manufacturing.err_time_unit", unit=step.time_unit, units=", ".join(_WORKFLOW_TIME_UNITS)),
            )
        if step.ref_file_id and step.ref_file_id not in file_ids:
            raise HTTPException(
                status_code=422,
                detail=t("manufacturing.err_step_file_not_attached"),
            )
        data = step.model_dump()
        data["id"] = step.id or str(uuid.uuid4())
        data["time_minutes"] = workflow_step_minutes(step.time_value, step.time_unit)
        steps.append(data)

    workflow = {"steps": steps}
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=item_id,
        entity_type="item",
        event_type="item.workflow.set",
        data={"workflow": workflow},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "workflow": workflow}


async def _apply_standard_cost(session: AsyncSession, company_id, user, item_id: str,
                               item_state: dict, recipe: dict) -> None:
    """Keep a manufactured item's cost_price equal to its rolled standard cost.

    The recipe is the single source of truth for a manufactured item's cost, so cost_price
    tracks the rolled unit cost automatically (no manual "apply" step). Only fires for a
    real recipe (has components) and only when the value actually changes, so editing a
    non-cost field or re-saving the same value emits no redundant pricing event.
    """
    if not recipe.get("components"):
        return
    new_cost = recipe.get("unit_cost")
    if new_cost is None:
        return
    current = replaced_price(item_state, "cost_price")
    if current is not None and current == to_float(new_cost):
        return
    await emit_event(
        session, company_id=company_id, entity_id=item_id, entity_type="item",
        event_type="item.pricing.set", data={"price_type": "cost_price", "new_price": new_cost, "old_price": current},
        actor_id=user.id, location_id=None, source="auto", idempotency_key=str(uuid.uuid4()), metadata_={},
    )


class BuildBody(BaseModel):
    quantity: FiniteFloat = 1.0
    # One-tap build: create the run and immediately issue components + receive output + complete,
    # all in one action (restaurant / simple make-to-stock). False leaves a Planned run to be
    # issued/received step by step (jewelry stock room / WIP).
    complete: bool = False
    idempotency_key: str | None = None


@router.post("/items/{item_id}/build", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Start a production run to build a number of an item from its recipe.")
async def build_item(
    item_id: str,
    payload: BuildBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create a production run to build N of a manufacturable item — inputs expand from its recipe.

    With ``complete=true`` this is a one-tap build: the run is created, its components issued,
    its output received as a discrete lot, and the run completed in a single call.
    """
    item = await session.get(Projection, {"company_id": company_id, "entity_id": item_id})
    if item is None or item.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("manufacturing.err_item_not_found"))
    movements.require_stock(item.state or {}, item_id)
    if not is_manufacturable(item.state):
        raise HTTPException(status_code=422, detail=t("manufacturing.err_item_has_no_recipe_build_from"))
    refuse_draft(item.state or {}, item_id)
    key = payload.idempotency_key or str(uuid.uuid4())
    # The run id follows the key, so a retried build finds the run it made instead of a second one.
    order_id = f"mfg:{uuid.uuid5(movements.MFG_LOT_NS, f'build:{key}')}"
    entry = await _emit_order_created(
        session, company_id, order_id,
        {
            "description": f"Build {plain_number(payload.quantity)} x {item.state.get('sku', '')}",
            "order_type": "assembly", "inputs": await _recipe_inputs(session, company_id, item.state, payload.quantity),
            # The product this run makes — links the run to its product Manufacturing tab.
            "output_item_id": item_id,
        },
        quantity=payload.quantity, request={"build": item_id, **payload.model_dump(exclude={"idempotency_key"})},
        actor_id=user.id, idempotency_key=key,
    )
    if payload.complete:
        await movements.complete(session, company_id, user.id, order_id, {}, f"build:{key}",
                                 at=datetime.now(timezone.utc).isoformat(), quantity=payload.quantity)
    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id}


async def _all_item_states(session: AsyncSession, company_id) -> dict[str, dict]:
    """Load every item's projection state for this company, keyed by entity_id."""
    rows = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "item")
    )).scalars().all()
    return {r.entity_id: r.state for r in rows}


async def _all_runs(session: AsyncSession, company_id) -> list[Projection]:
    """Every production run of this company, by id: a reader sorting them by time alone keeps
    runs made at one moment in the same order on every read."""
    return list((await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "mfg_order")
        .order_by(Projection.entity_id)
    )).scalars().all())


def _deps_from_states(states: dict[str, dict]) -> dict[str, set[str]]:
    """item_id -> set of component item_ids it directly uses (for where_used)."""
    return {
        iid: {c.get("item_id") for c in (st.get("recipe") or {}).get("components", []) if c.get("item_id")}
        for iid, st in states.items()
    }


async def _recost_one(session: AsyncSession, company_id, user, item_id: str, states: dict[str, dict]) -> dict | None:
    """Re-roll a manufactured item's recipe from current component costs and persist it.

    Returns the fresh recipe, or None if the item has no recipe. roll_up_cost recomputes the
    whole subtree live from current leaf costs, so re-costing order does not affect correctness.
    """
    st = states.get(item_id) or {}
    recipe = st.get("recipe")
    if not recipe or not recipe.get("components"):
        return None
    try:
        breakdown = roll_up_cost(recipe, states.get, _path=frozenset({item_id}))
    except RecipeError:
        # A recipe an older release saved that cannot make anything keeps its last cost until
        # it is corrected; it never stops the products around it being re-costed.
        return None
    new_recipe = {**recipe, **breakdown}
    await emit_event(
        session, company_id=company_id, entity_id=item_id, entity_type="item",
        event_type="item.recipe.set", data={"recipe": new_recipe}, actor_id=user.id,
        location_id=None, source="api", idempotency_key=str(uuid.uuid4()), metadata_={"recosted": True},
    )
    # Mark-to-market also flows through to cost_price (same rule as a direct recipe edit).
    await _apply_standard_cost(session, company_id, user, item_id, st, new_recipe)
    states[item_id] = {**st, "recipe": new_recipe, "cost_price": new_recipe.get("unit_cost")}
    return new_recipe


async def _recost_dependents_of(session: AsyncSession, company_id, user, item_id: str,
                                states: dict[str, dict] | None = None) -> list[str]:
    """Re-roll every item whose recipe uses ``item_id`` (directly or transitively) and persist.

    Does not commit — the caller owns the transaction. Order-independent: roll_up_cost recomputes
    each ancestor's whole subtree live from current leaf costs.
    """
    if states is None:
        states = await _all_item_states(session, company_id)
    targets = where_used(item_id, _deps_from_states(states))
    return [tid for tid in targets if await _recost_one(session, company_id, user, tid, states) is not None]


@router.post("/items/{item_id}/recost-dependents", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Update the cost of every item whose recipe uses this item.")
async def recost_dependents(
    item_id: str,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Re-cost every item whose recipe uses this one — mark-to-market.

    Called automatically after a component's cost changes (the inventory pricing page) so
    manufactured items that depend on it stay current with no manual step.
    """
    states = await _all_item_states(session, company_id)
    if item_id not in states:
        raise HTTPException(status_code=404, detail=t("manufacturing.err_item_not_found"))
    recosted = await _recost_dependents_of(session, company_id, user, item_id, states)
    await session.commit()
    return {"recosted": recosted, "count": len(recosted)}


# ---------------------------------------------------------------------------
# Manufacture-from-document endpoints (List / Pro Forma / Invoice → orders)
# ---------------------------------------------------------------------------

def _product_of(item_id: str, states: dict[str, dict]) -> str:
    """The product a document line or a lot stands for: a lot of a manufacturable product (a
    produced lot, or units carved off the product or one of its lots) is that product."""
    st = states.get(item_id) or {}
    for owner in (st.get("parent_item_id"), st.get("catalog_item_id")):
        if owner and owner != item_id and is_manufacturable(states.get(owner)):
            return owner
    return item_id


async def _open_demand(session: AsyncSession, company_id, states: dict[str, dict],
                       docs: list[Projection], runs: list[Projection]) -> list[tuple[Projection, str, float]]:
    """(document, product, quantity) for what each demand document still has to receive of
    each product: what its physical lines ordered less what has been sent against them and
    not taken back, read from the fulfillment record. A production order asks for its whole
    quantity of a product until its own ``runs`` have received it all."""
    docs = [d for d in docs if not _skip_as_demand(d.state or {})]
    received = await _received_by_order(session, company_id, runs, {
        d.entity_id for d in docs if (d.state or {}).get("doc_type") == "production_order"})
    out: list[tuple[Projection, str, float]] = []
    lines = await outstanding_physical_lines(session, company_id, docs)
    for doc in docs:
        units_per_product: dict[str, float] = {}
        for line in lines.get(doc.entity_id, []):
            product = _product_of(line.item_id, states)
            if line.outstanding > 1e-9:
                units_per_product[product] = units_per_product.get(product, 0.0) + line.outstanding
        out.extend((doc, product, qty) for product, qty in units_per_product.items()
                   if (doc.entity_id, product) not in received
                   or received[doc.entity_id, product] < qty - movements.EPS)
    return out


# Document statuses whose lines no longer drive production.
_CLOSED_DOC_STATUSES = {"void", "cancelled", "converted", "expired"}


def _skip_as_demand(doc_state: dict) -> bool:
    """Should this document's lines be ignored as production demand?

    Only customer invoices and internal production orders drive production - nothing
    else (quotations, transfers, audits and other lists, bills, POs, etc. are not demand). Closed docs
    never drive production. A draft invoice is a pro forma - a tentative, pre-sale document - so it is
    NOT counted as committed demand. An internal production order is likewise only active demand once
    finalized (a draft production order is still being composed)."""
    if doc_state.get("doc_type") not in ("invoice", "production_order"):
        return True
    status = (doc_state.get("status") or "")
    if status in _CLOSED_DOC_STATUSES:
        return True
    if status == "draft" and doc_state.get("doc_type") in ("production_order", "invoice"):
        return True
    return False


def _peg_order(doc: dict) -> tuple:
    """The order supply is pegged to a row's documents in: soonest due first, undated last, then
    the oldest document, then by document id - never the order the database returned them in."""
    return doc.get("due") is None, doc.get("due") or "", doc.get("created_at") or "", doc.get("doc_id") or ""


_QTY_PLACES = 6  # the most decimals a unit allows: rounding here only clears float noise


def _peg(row: dict) -> None:
    """Settle a Production Planning row: each document's own reserved stock (``reserved``) covers it
    first, then free stock (on hand less what is reserved) plus what open runs still have to give
    is FIFO-assigned to what is left, in _peg_order. Annotates each doc in place with covered /
    shortfall / coverage (covered|partial|short) and sets the row's to_make."""
    remaining = max(0.0, row["on_hand"] - sum(d["reserved"] for d in row["docs"]) + row["in_progress"])
    for d in sorted(row["docs"], key=_peg_order):
        q = float(d.get("quantity") or 0)
        free = min(remaining, q - d["reserved"])
        remaining -= free
        covered_qty = d["reserved"] + free
        d["covered"] = round(covered_qty, _QTY_PLACES)
        d["shortfall"] = round(max(0.0, q - covered_qty), _QTY_PLACES)
        d["coverage"] = "covered" if covered_qty >= q else ("partial" if covered_qty > 0 else "short")
    row["to_make"] = round(max(0.0, row["demand"] - row["on_hand"] - row["in_progress"]), _QTY_PLACES)


def _in_progress_by_item(runs: list) -> dict[str, float]:
    """Output open production runs (planned/in_progress/on_hold) still have to receive, the
    product and each extra, summed per item. What a run already received is a lot on hand, so only the rest is supply to come."""
    out: dict[str, float] = {}
    for r in runs:
        rs = r.state or {}
        if (rs.get("status") or "").lower() not in INCOMPLETE_RUN_STATUSES:
            continue
        for item_id, units_left in outputs_to_receive(rs):
            if item_id:
                out[item_id] = out.get(item_id, 0.0) + units_left
    return out


async def _received_by_order(session: AsyncSession, company_id, runs: list[Projection],
                             orders: set[str]) -> dict[tuple[str, str], float]:
    """What the runs made for each production order in ``orders`` received of each product: the
    product a run makes, its extras, and the lots an older release received before value was
    tracked. An order is done once its runs received it all; undoing a receipt opens it again."""
    out: dict[tuple[str, str], float] = {}
    for r in runs:
        rs = r.state or {}
        order, product = rs.get("source_doc_id"), rs.get("output_item_id")
        if order not in orders:
            continue
        older = await movements.untracked_lots(session, company_id, r.entity_id, rs) or []
        for x in [*(rs.get("receipts") or []), *older]:
            key = (order, x.get("output_item_id") or product)
            out[key] = out.get(key, 0.0) + float(x.get("quantity") or 0)
    return out


async def _compute_to_make(session: AsyncSession, company_id) -> list[dict]:
    """Open demand aggregated BY PRODUCT across every open demand document (customer
    invoices/pro formas/lists + internal production orders), netted against on-hand stock AND
    in-progress production, with each demanding document pegged to supply (see _peg).

    Stock reserved to a document serves only that document, as fulfillment ships it: each
    document's own reserved stock covers its demand first and no other document may take it;
    stock reserved to a memo or any document not on the row covers nothing. On hand is the free
    stock plus what the row's documents hold for themselves (up to their demand).

    A production order leaves the board once its own runs have received all it asks for (see
    _open_demand). What they received until then counts as on hand.

    Each row: the manufacturable product, total open demand, on hand, in progress, net to make
    (demand - on hand - in progress, clamped at 0), the soonest due date, the per-document
    breakdown with what it holds reserved and its pegged coverage, and the rolled est unit cost /
    est cost / est hours. Rows
    where the product is not manufacturable (no recipe) are skipped. Sort: no-due-date first,
    then earliest due, then name (act on undated/soonest first)."""
    states = await _all_item_states(session, company_id)
    docs = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type.in_(("doc", "list")),
        )
    )).scalars().all()

    runs = await _all_runs(session, company_id)
    free, held = _stock_by_product(states)
    currency = books_currency(await current_settings(session, company_id))
    agg: dict[str, dict] = {}
    for doc, item_id, qty in await _open_demand(session, company_id, states, docs, runs):
        if not is_manufacturable(states.get(item_id)):
            continue
        st = doc.state or {}
        ref = st.get("ref_id") or doc.entity_id
        due = st.get("due_date") or st.get("promised_date") or None
        ist = states.get(item_id)
        row = agg.setdefault(item_id, {
            "item_id": item_id, "sku": (ist or {}).get("sku"), "name": (ist or {}).get("name"),
            "demand": 0.0, "docs": {}, "due": None,
        })
        row["demand"] += qty
        d = row["docs"].setdefault(doc.entity_id, {
            "doc_id": doc.entity_id, "doc_number": ref,
            "doc_type": st.get("doc_type") or doc.entity_type,
            "contact_name": st.get("contact_name") or "", "due": due, "quantity": 0.0,
            "created_at": doc.created_at.isoformat() if doc.created_at else "",
        })
        d["quantity"] += qty
        d["reserved"] = min(d["quantity"], held.get((item_id, doc.entity_id), 0.0))
        if due and (row["due"] is None or due < row["due"]):
            row["due"] = due

    in_progress = _in_progress_by_item(runs)

    hours_per_day = await _default_hours_per_day(session, company_id)
    items: list[dict] = []
    for item_id, row in agg.items():
        ist = states.get(item_id) or {}
        docs_list = sorted(row["docs"].values(), key=_peg_order)
        plan = {"demand": row["demand"], "docs": docs_list, "in_progress": in_progress.get(item_id, 0.0),
                "on_hand": free.get(item_id, 0.0) + sum(d["reserved"] for d in docs_list)}
        _peg(plan)
        to_make_qty = plan["to_make"]
        recipe = ist.get("recipe") or {}
        unit_cost = to_decimal(recipe.get("unit_cost"))
        try:
            hours_per_unit = labor_hours(recipe, hours_per_day) / output_quantity(recipe)
        except RecipeError:
            hours_per_unit = None  # an older recipe that cannot make anything has no time to show
        items.append({
            **{k: row[k] for k in ("item_id", "sku", "name", "due")},
            "unit": ist.get("sell_by") or ist.get("unit"),
            "demand": row["demand"], "on_hand": plan["on_hand"], "in_progress": plan["in_progress"],
            "to_make": to_make_qty,
            "doc_count": len(docs_list), "docs": docs_list,
            "est_unit_cost": to_float(round_rate(unit_cost, currency)),
            "est_cost": to_float(round_money(unit_cost * to_decimal(to_make_qty), currency)),
            "est_hours": None if hours_per_unit is None else round(hours_per_unit * to_make_qty, 2),
        })
    items.sort(key=lambda r: (r["due"] is not None, r["due"] or "", (r["sku"] or r["name"] or "")))
    return items


@router.get("/to-make", openapi_extra={"x-celerp-agent": True}, summary="List what needs making to meet open orders, product by product.")
async def to_make(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The product-centric demand board (see _compute_to_make)."""
    items = await _compute_to_make(session, company_id)
    return {"items": items, "total": len(items)}


class BulkBuildBody(BaseModel):
    item_ids: list[str] = Field(default_factory=list)


async def _emit_work_order(session, company_id, actor_id, item_id: str, item_state: dict, qty: float,
                           source: dict | None = None, *, key: str | None = None,
                           request: dict | None = None) -> str:
    """Create a work order (mfg_order) to build qty of item_id, optionally linked 1:1 to a source
    order line via source_doc_* fields. With ``key`` the run's id follows the key and ``request``
    identifies it, so the same request names the same run. Returns the order id; the caller commits."""
    order_id = f"mfg:{uuid.uuid5(movements.MFG_LOT_NS, key) if key else uuid.uuid4()}"
    data = {
        "description": f"Build {plain_number(qty)} x {item_state.get('sku', '')}",
        "order_type": "assembly", "inputs": await _recipe_inputs(session, company_id, item_state, qty), "output_item_id": item_id,
    }
    if source:
        data.update({k: v for k, v in source.items() if v not in (None, "")})
    await _emit_order_created(session, company_id, order_id, data, quantity=qty, request=request or data,
                              actor_id=actor_id, idempotency_key=key)
    return order_id


def _reserve(rows: dict[str, dict], run_state: dict) -> None:
    """Count what a new run is still to give, its product and each extra, in progress on the
    Production Planning ``rows`` (by product), as the board would show once the run exists: what
    is left to make, and each document's pegged shortfall."""
    for item_id, units in outputs_to_receive(run_state):
        if item_id in rows:
            rows[item_id]["in_progress"] += units
            _peg(rows[item_id])


def _line_source(doc: dict) -> dict:
    """Denormalised source-order fields stored on a work order so it shows which order it's for."""
    return {
        "source_doc_id": doc.get("doc_id"), "source_doc_number": doc.get("doc_number"),
        "source_doc_type": doc.get("doc_type"), "source_contact_name": doc.get("contact_name"),
        "source_due": doc.get("due"),
    }


class WorkOrderLineRef(BaseModel):
    item_id: str
    doc_id: str = ""  # the demand document the work order is for (1:1 link); blank = make-to-stock


class MakeWorkOrdersBody(BaseModel):
    lines: list[WorkOrderLineRef] = Field(default_factory=list)
    complete: bool = False  # one-tap: also issue components, receive output and close each work order
    idempotency_key: str | None = None


@router.post("/to-make/make", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Create a work order for each chosen line of the to-make list.")
async def make_work_orders(
    payload: MakeWorkOrdersBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create one work order per selected demand line, linked 1:1 to its source order, for the
    line's net shortfall (the FIFO-pegged uncovered quantity). With ``complete=true`` each is also
    issued, received and closed. This is Production Planning's 'Make selected' / 'Make & complete'."""
    out = await _once(session, company_id, user.id, "make_selected", payload,
                      lambda key: make_selected(session, company_id, user.id, payload.lines, payload.complete, key))
    await session.commit()
    return out


async def _once(session: AsyncSession, company_id, user_id, action: str, payload: BaseModel, act) -> dict:
    """One keyed action on many runs or demand lines: ``act(key)`` does it, each run or line
    deriving its own key from ``key``. The key names the whole action: sent again with the
    same request it returns the first answer and acts on nothing, not even a line or run the
    first pass skipped that could now be acted on; sent with a different request it is
    refused. The record is checked and written under the company lock. The caller commits."""
    if not payload.idempotency_key:
        return await act(uuid.uuid4().hex)
    await lock_company(session, company_id)
    key = f"mfg:operation:{payload.idempotency_key}"
    fingerprint = request_fingerprint({action: payload.model_dump(exclude={"idempotency_key"})})
    stored = await find_event_by_idempotency(session, company_id, key)
    if stored is not None:
        if stored.event_type != "mfg.operation.recorded" or (stored.metadata_ or {}).get("request") != fingerprint:
            raise movements.refuse(409, "key_reused", "That action was already sent with different details. "
                                   "Check the list, then try again.")
        return stored.data["result"]
    result = await act(payload.idempotency_key)
    await emit_event(
        session, company_id=company_id, entity_id=f"mfg_operation:{uuid.uuid5(uuid.NAMESPACE_URL, key)}",
        entity_type="mfg_operation", event_type="mfg.operation.recorded",
        data={"action": action, "result": result}, actor_id=user_id, location_id=None, source="api",
        idempotency_key=key, metadata_={"request": fingerprint})
    return result


async def make_selected(session: AsyncSession, company_id, user_id, lines: list[WorkOrderLineRef],
                        complete: bool, operation: str) -> dict:
    """Make selected: the shortfall is judged under the company lock, from demand and supply
    as they stand once any other Make selected has finished, and each run made counts,
    extras included, as supply for the lines after it. Each selected line makes at most one run per action
    ``operation``: the same action sent again returns the runs it made. The caller commits."""
    selected = list(dict.fromkeys((ln.item_id, ln.doc_id) for ln in lines))
    if not selected:
        return {"created": [], "skipped": []}
    await lock_company(session, company_id)
    at = datetime.now(timezone.utc).isoformat()
    rows = {r["item_id"]: r for r in await _compute_to_make(session, company_id)}
    states = await _all_item_states(session, company_id)
    created: list[dict] = []
    skipped: list[dict] = []
    # Each product's orders are made in the order supply is pegged to them (_peg_order), and
    # stock last, so each run covers the order it is made for.
    first = {item_id: n for n, (item_id, _) in reversed(list(enumerate(selected)))}
    docs = {(r["item_id"], d["doc_id"]): d for r in rows.values() for d in r["docs"]}

    def pegged(line):
        item_id, doc_id = line
        return first[item_id], not doc_id, _peg_order(docs.get(line) or {"doc_id": doc_id})

    async def skip(item_id, doc_id, reason):
        # An order already made is no longer among the open ones, so its number is read from it.
        doc = await session.get(Projection, {"company_id": company_id, "entity_id": doc_id}) if doc_id else None
        skipped.append({"item_id": item_id, "doc_id": doc_id, "reason": reason,
                        "sku": (states.get(item_id) or {}).get("sku"),
                        "doc_number": (doc.state or {}).get("ref_id") if doc else None})

    for item_id, doc_id in sorted(selected, key=pegged):
        key = mfg_idem_key(doc_id, item_id, operation)
        request = {"make": item_id, "doc": doc_id, "complete": complete}
        made = await _created_before(session, company_id, f"mfg:created:{key}", request_fingerprint(request))
        if made is not None:
            qty = float(made.data["expected_outputs"][0]["quantity"])
            created.append({"item_id": item_id, "doc_id": doc_id, "run_id": made.entity_id, "quantity": qty})
            continue
        row, st = rows.get(item_id), states.get(item_id)
        if not is_manufacturable(st):
            await skip(item_id, doc_id, "not manufacturable")
            continue
        # An order that no longer asks for the product is never made from what other orders are short.
        doc = docs.get((item_id, doc_id))
        qty = to_float(doc["shortfall"] if doc else row["to_make"] if row and not doc_id else 0)
        if qty <= 0:
            await skip(item_id, doc_id, "nothing to make")
            continue
        order_id = await _emit_work_order(session, company_id, user_id, item_id, st, qty,
                                          _line_source(doc) if doc else None, key=key, request=request)
        run = await session.get(Projection, {"company_id": company_id, "entity_id": order_id})
        _reserve(rows, run.state)
        if complete:
            await movements.complete(session, company_id, user_id, order_id, {}, key, at=at, quantity=qty)
        created.append({"item_id": item_id, "doc_id": doc_id, "run_id": order_id, "quantity": qty})
    return {"created": created, "skipped": skipped}


async def auto_create_work_orders_on_finalize(session, entity_id, doc_state, company_id, user_id,
                                              doc_type=None, **kwargs) -> None:
    """doc_finalize_hook: when the company has work-order auto-creation enabled, make a linked work
    order for each manufacturable product on the just-finalized order for what that order is still
    short. The shortfall is Make selected's, judged under the company lock finalizing holds: stock
    on hand including lots, production in progress, and supply pegged to orders soonest due first.
    Runs inside the finalize transaction (the caller commits); failures are reported, never fatal."""
    settings = await movements.mfg_settings(session, company_id)
    if not settings.get("auto_create_work_orders"):
        return
    auto_complete = bool(settings.get("auto_complete_work_orders"))
    at = datetime.now(timezone.utc).isoformat()
    completed: list[str] = []
    failed: list[str] = []
    not_created: list[dict] = []
    states = await _all_item_states(session, company_id)
    # One action per finalize: a re-finalize after a revert to draft is a new one.
    operation = f"finalize:{entity_id}:{int((doc_state or {}).get('revert_count') or 0)}"
    doc = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    products = dict.fromkeys(item_id for _doc, item_id, _qty in await _open_demand(
        session, company_id, states, [doc] if doc is not None else [],
        await _all_runs(session, company_id)))
    for item_id in products:
        # Each product in a savepoint, so one that cannot be made leaves the others' runs.
        try:
            async with session.begin_nested():
                made = await make_selected(session, company_id, user_id,
                                           [WorkOrderLineRef(item_id=item_id, doc_id=entity_id)], False, operation)
        except HTTPException as exc:
            not_created.append(catalog_refusal("notice.mfg_not_created.product",
                                               product=(states.get(item_id) or {}).get("sku") or item_id,
                                               refusal=keyed_reason(exc)))
            continue
        if not auto_complete:
            continue
        for line in made["created"]:
            # Complete the planned run on the spot, inside a savepoint so a mid-completion failure
            # (e.g. a raised event) rolls back only this line to a surviving planned run and neither
            # aborts the loop nor escapes the hook into the finalize commit.
            try:
                async with session.begin_nested():
                    await movements.complete(session, company_id, user_id, line["run_id"], {}, "finalize", at=at,
                                             quantity=line["quantity"])
                completed.append(line["run_id"])
            except Exception as exc:
                failed.append(line["run_id"])
                log.warning("auto-complete failed for %s: %s", line["run_id"], exc)

    if not (not_created or (auto_complete and (completed or failed))):
        return
    # Disclose the automatic action (GDR 2d), itself savepoint-guarded so a failed notification
    # flush/prune cannot abort the invoice commit.
    try:
        async with session.begin_nested():
            if not_created:
                await _finalize_notice(session, company_id, "not_created", "high",
                                       "/manufacturing/to-make", n=len(not_created), products=not_created)
            if auto_complete and failed:
                await _finalize_notice(session, company_id, "not_completed", "high",
                                       "/manufacturing/production?status=planned", n=len(failed),
                                       runs=", ".join(failed))
            elif auto_complete and completed:
                await _finalize_notice(session, company_id, "auto_completed", "medium",
                                       "/manufacturing/production", n=len(completed), runs=", ".join(completed))
    except Exception as exc:
        log.warning("work order notification failed: %s", exc)


async def _finalize_notice(session: AsyncSession, company_id, outcome: str, priority: str, action_url: str,
                           **params) -> None:
    """A notice of what an invoice's posting did to its work orders, stored in English with
    the keys each reader's language is shown from; a param may be a list of refusals."""
    title = catalog_refusal(f"notice.mfg_{outcome}.title")
    body = catalog_refusal(f"notice.mfg_{outcome}.body", **params)
    await notif_svc.create(session, company_id, category="manufacturing", title=title["message"],
                           body=body["message"], priority=priority, action_url=action_url,
                           i18n={"title": title["message_key"], "body": body["message_key"],
                                 "params": body["params"]})


@router.post("/to-make/requirements", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Total the raw materials and sub-assemblies chosen to-make lines need.")
async def bulk_requirements(
    payload: BulkBuildBody,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Aggregated, recursively-exploded raw-material + sub-assembly requirements to make the net
    shortfall of the selected products - the 'Print component requirements' pick list."""
    rows = {r["item_id"]: r for r in await _compute_to_make(session, company_id)}
    states = await _all_item_states(session, company_id)
    lines: list[tuple[str, float]] = []
    products: list[dict] = []
    for item_id in payload.item_ids:
        qty = to_float((rows.get(item_id) or {}).get("to_make") or 0)
        if qty <= 0 or not is_manufacturable(states.get(item_id)):
            continue
        lines.append((item_id, qty))
        ist = states.get(item_id) or {}
        products.append({"item_id": item_id, "sku": ist.get("sku"), "name": ist.get("name"),
                         "quantity": qty, "unit": ist.get("sell_by") or ist.get("unit")})
    try:
        demand = explode_demand(lines, states.get) if lines else {"sub_assemblies": {}, "raw_materials": {}}
    except RecipeError as exc:
        raise HTTPException(status_code=422, detail=exc.detail)

    def _detail(d: dict[str, float]) -> list[dict]:
        return [
            {"item_id": iid, "sku": (states.get(iid) or {}).get("sku"),
             "name": (states.get(iid) or {}).get("name"), "quantity": q,
             "unit": (states.get(iid) or {}).get("sell_by") or (states.get(iid) or {}).get("unit")}
            for iid, q in sorted(d.items(), key=lambda kv: (states.get(kv[0]) or {}).get("sku") or kv[0])
        ]

    # The selected products are shown in `products`; drop them from sub-assemblies so that section
    # lists only intermediate manufactured parts (not the finished goods themselves).
    selected_ids = {item_id for item_id, _ in lines}
    subs = {k: v for k, v in demand["sub_assemblies"].items() if k not in selected_ids}
    return {
        "products": products,
        "sub_assemblies": _detail(subs),
        "raw_materials": _detail(demand["raw_materials"]),
    }


class BulkRunActionBody(BaseModel):
    run_ids: list[str] = Field(default_factory=list)
    action: str = ""
    idempotency_key: str | None = None


_BULK_RUN_ACTIONS = {"start", "issue", "return", "complete", "hold", "resume", "cancel"}


@router.post("/bulk-action", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key", "x-celerp-agent-selection": "run_ids"}, summary="Apply one action, such as start or complete, to several production runs at once.")
async def bulk_run_action(
    payload: BulkRunActionBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Apply a lifecycle action (start/issue/return/complete/hold/resume/cancel) to many runs at once.
    Runs in a state that does not permit the action are skipped (not a hard error)."""
    action = payload.action
    if action not in _BULK_RUN_ACTIONS:
        raise HTTPException(status_code=422, detail=t("manufacturing.err_unknown_bulk_action_action", action=action))
    out = await _once(session, company_id, user.id, "bulk_action", payload,
                      lambda rk: _bulk_run_action(session, company_id, user.id, payload.run_ids, action, rk))
    await session.commit()
    return out


async def _bulk_run_action(session: AsyncSession, company_id, user_id, run_ids: list[str], action: str,
                           rk: str) -> dict:
    """Each run's movements derive their own keys from ``rk`` and the run id."""
    at = datetime.now(timezone.utc).isoformat()

    done: list[str] = []
    skipped: list[dict] = []
    for run_id in run_ids:
        try:
            await _get_order(session, company_id, run_id)
        except HTTPException:
            skipped.append({"id": run_id, "reason": f"Production run {run_id} was not found.",
                            "message_key": "mfg.run_not_found", "params": {"order": run_id}})
            continue
        try:
            # Each run commits or rolls back on its own, so a run that cannot take the action
            # leaves nothing half done and the others still go through.
            async with session.begin_nested():
                if action == "start":
                    await movements.transition(session, company_id, user_id, run_id, "start",
                                               {"started_by": str(user_id)}, rk, at=at)
                elif action == "hold":
                    await movements.transition(session, company_id, user_id, run_id, "hold", {"reason": None}, rk, at=at)
                elif action == "resume":
                    await movements.transition(session, company_id, user_id, run_id, "resume",
                                               {"resumed_by": str(user_id)}, rk, at=at)
                elif action == "cancel":
                    await movements.cancel(session, company_id, user_id, run_id, None, rk, at=at)
                elif action == "issue":
                    moved = await movements.issue(session, company_id, user_id, run_id, None, rk, at=at)
                    if not moved["issued"]:
                        raise movements.refuse(409, "nothing_to_issue",
                                               "Nothing to issue: this run already has all its components.")
                elif action == "return":
                    moved = await movements.return_materials(session, company_id, user_id, run_id, None, rk, at=at)
                    if not moved["returned"]:
                        raise movements.refuse(409, "nothing_to_return",
                                               "Nothing to return: no components are issued to this run.")
                elif action == "complete":
                    await movements.complete(session, company_id, user_id, run_id, {}, rk, at=at)
            done.append(run_id)
        except HTTPException as e:
            # A refusal keeps its message_key and params so the UI can say why in the user's language.
            detail = e.detail if isinstance(e.detail, dict) else {"message": str(e.detail)}
            skipped.append({"id": run_id, "reason": detail.get("message"),
                            **{k: v for k, v in detail.items() if k in ("message_key", "params")}})
        except UnbalancedJournalEntry as e:
            # A refused journal entry rolls back everything the run wrote, as a refusal does.
            # Any other failure is not a refusal: it fails the whole action, keeping nothing.
            skipped.append({"id": run_id, "reason": failure_reason(e)})
    return {"done": done, "skipped": skipped}


def _run_makes(run_state: dict, item_id: str, item_sku: str) -> bool:
    """Does this run produce the given product? Match on output_item_id, else output SKU."""
    if run_state.get("output_item_id") == item_id:
        return True
    return any((o.get("sku") and o.get("sku") == item_sku) for o in run_state.get("expected_outputs", []))


@router.get("/items/{item_id}/hub", openapi_extra={"x-celerp-agent": True}, summary="Show an item's manufacturing overview, with open demand, runs and recipe.")
async def item_manufacturing_hub(
    item_id: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The product Manufacturing-tab data: open demand for this product (which documents want it)
    + the production runs that make it. SKUs are resolved for human-readable display."""
    item = await session.get(Projection, {"company_id": company_id, "entity_id": item_id})
    if item is None or item.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("manufacturing.err_item_not_found"))
    item_sku = (item.state or {}).get("sku")
    states = await _all_item_states(session, company_id)

    # Demand: open document lines for this product.
    docs = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id, Projection.entity_type.in_(("doc", "list")),
        )
    )).scalars().all()
    all_runs = await _all_runs(session, company_id)
    demand = []
    for doc, product, qty in await _open_demand(session, company_id, states, docs, all_runs):
        if product == item_id:
            st = doc.state or {}
            demand.append({
                "doc_id": doc.entity_id, "doc_number": st.get("ref_id") or doc.entity_id,
                "doc_type": st.get("doc_type") or doc.entity_type,
                "contact_name": st.get("contact_name") or "", "quantity": qty,
                "due": st.get("due_date") or st.get("promised_date") or None,
            })

    # Runs that make this product, newest first, with input and received lot SKUs resolved.
    runs = []
    for r in all_runs:
        if not _run_makes(r.state or {}, item_id, item_sku):
            continue
        rs = r.state or {}
        inputs = [
            {**i, "sku": (states.get(i.get("item_id")) or {}).get("sku"),
             "name": (states.get(i.get("item_id")) or {}).get("name")}
            for i in rs.get("inputs", [])
        ]
        receipts = []
        for x in rs.get("receipts") or []:
            lot = states.get(x.get("lot_item_id")) or {}
            receipts.append({**x, "sku": lot.get("sku"), "barcode": lot.get("barcode")})
        runs.append({**rs, "id": r.entity_id, "inputs": inputs, "receipts": receipts,
                     "created_at": r.created_at.isoformat() if r.created_at else None})
    runs.sort(key=lambda x: x.get("created_at") or "", reverse=True)

    # Coverage per demand line (Needed/Partial/Covered) from the FIFO pegging - shows at a glance
    # which orders still need making.
    my_row = next((r for r in await _compute_to_make(session, company_id) if r.get("item_id") == item_id), None)
    cov_by_doc = {d.get("doc_id"): d.get("coverage") for d in (my_row or {}).get("docs", [])}
    for d in demand:
        d["coverage"] = cov_by_doc.get(d.get("doc_id"))

    return {"demand": demand, "runs": runs}


# ---------------------------------------------------------------------------
# Import endpoints
# ---------------------------------------------------------------------------

@router.get("/import/template", response_class=PlainTextResponse, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/manufacturing/import/template"}, summary="Download the spreadsheet template for importing manufacturing records.")
async def import_manufacturing_template():
    return PlainTextResponse(
        "entity_id,event_type,idempotency_key\n",
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=manufacturing.csv"},
    )


# What an imported run may say about itself: what it makes and from what, and its planning
# fields. Progress, status and value come only from the run's own movements.
_IMPORTED_FIELDS = ("planned_start", "priority", "source_doc_id", "source_doc_number",
                    "source_doc_type", "source_contact_name", "source_due")
# Listing outputs is refused on import as on every other door: a run makes its product, and
# its extras come only from also_produces.
_REFUSED_ON_IMPORT = ("expected_outputs", "outputs")


def _imported_order(data: dict) -> tuple[dict, float]:
    """An imported run's creation data and quantity, held to the same model as POST /manufacturing."""
    order = MfgOrderCreate(**{k: v for k, v in data.items()
                              if k in MfgOrderCreate.model_fields or k in _REFUSED_ON_IMPORT}
                           ).model_dump(exclude_none=True, exclude={"idempotency_key"})
    quantity = order.pop("quantity")
    return {**order, **{k: data[k] for k in _IMPORTED_FIELDS if data.get(k) not in (None, "")}}, quantity


async def _imported_before(session: AsyncSession, company_id, rec, fingerprint: str) -> bool:
    """Whether this record is already imported: its key made this same run (the same key with
    anything different is refused), or an older release imported this exact record under it.
    Any other record whose id is already taken is refused, never skipped."""
    if await _created_before(session, company_id, f"mfg:created:{rec.idempotency_key}", fingerprint) is not None:
        return True
    older = await find_event_by_idempotency(session, company_id, rec.idempotency_key)
    if older is not None and older.event_type == "mfg.order.created" and older.entity_id == rec.entity_id \
            and older.data == rec.data:
        return True
    if await session.get(Projection, {"company_id": company_id, "entity_id": rec.entity_id}) is not None:
        raise HTTPException(status_code=409, detail=t("manufacturing.err_import_id_conflict"))
    return False


@router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of manufacturing records from a spreadsheet.")
async def batch_import_manufacturing(
    body: MfgBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    # The company, then every item any record names in one sorted pass, before the first
    # check or write: the order every other writer takes them in. The access the import
    # acts on is judged under the company lock.
    await locked_authority(session, company_id, user.id, ("manage_manufacturing", "import_export_data"))
    named: set[str] = set()
    for rec in body.records:
        try:
            named.update(_order_item_ids(rec.data))
        except HTTPException:
            pass  # refused with its reason when the record itself is written
    locked = await lock_projections(session, company_id, named)

    created = skipped = 0
    errors: list[str | dict] = []
    for rec in body.records:
        if rec.event_type != "mfg.order.created":
            if len(errors) < 10:
                errors.append(record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            skipped += 1
            continue
        try:
            order, quantity = _imported_order(rec.data)
            request = {"import": rec.entity_id, **order, "quantity": quantity}
            if await _imported_before(session, company_id, rec, request_fingerprint(request)):
                skipped += 1
                continue
            await _emit_order_created(
                session, company_id, rec.entity_id, order, quantity=quantity, request=request,
                actor_id=user.id, source=rec.source, idempotency_key=rec.idempotency_key,
                metadata_={"source_ts": rec.source_ts} if rec.source_ts else {}, locked=locked,
            )
            created += 1
        except Exception as exc:
            if len(errors) < 10:
                errors.append(row_refusal(rec.entity_id, exc))

    await session.commit()
    return BatchImportResult(created=created, skipped=skipped, errors=errors)


# ---------------------------------------------------------------------------
# Work Centers (relational master data, like Location) - registered before the
# catch-all GET /{order_id} so /work-centers is not swallowed by it.
# ---------------------------------------------------------------------------

DEFAULT_WORK_CENTER_NAME = "Default"


async def _default_hours_per_day(session: AsyncSession, company_id) -> float:
    """Working-day length from the company's default work center.

    Falls back to DEFAULT_HOURS_PER_DAY when the company has no default center
    or its value is unset/zero, so the board degrades to a neutral estimate
    rather than failing.
    """
    value = (await session.execute(
        select(WorkCenter.hours_per_day).where(
            WorkCenter.company_id == company_id, WorkCenter.is_default.is_(True),
        )
    )).scalars().first()
    return float(value or DEFAULT_HOURS_PER_DAY)


async def seed_default_work_center(session: AsyncSession, company_id) -> None:
    """Give a company its default work center, once.

    Shared by the on_company_created and on_modules_ready hooks and idempotent:
    a company that already has a default center (from either hook or the
    migration backfill) is left alone. The caller commits.
    """
    existing = (await session.execute(
        select(WorkCenter.id).where(
            WorkCenter.company_id == company_id, WorkCenter.is_default.is_(True),
        )
    )).scalars().first()
    if existing is not None:
        return
    session.add(WorkCenter(
        company_id=company_id, name=DEFAULT_WORK_CENTER_NAME,
        hours_per_day=DEFAULT_HOURS_PER_DAY, is_default=True,
    ))


async def provision_default_work_center_hook(*, session: AsyncSession, company_id) -> None:
    """on_company_created: seed the new company's default work center."""
    await seed_default_work_center(session, company_id)


async def backfill_default_work_center_hook(*, session: AsyncSession) -> None:
    """on_modules_ready: cover companies that enabled manufacturing after the
    migration ran, so they get a default center too. A company staged for a data
    migration is left alone until the migration finishes."""
    company_ids = (await session.execute(select(Company.id))).scalars().all()
    for company_id in company_ids:
        if await migrations.is_company_migration_staged(session, company_id):
            continue
        await seed_default_work_center(session, company_id)


async def settle_open_runs_hook(*, session: AsyncSession) -> None:
    """on_modules_ready: give every open run the work in progress its history proves
    (movements.settle_open_runs). Modules load by name, so Accounting has placed each
    company's stock first; a company whose stock is not placed yet waits for a later start.
    A company staged for a data migration is left alone, and one that fails is logged and
    retried on the next start."""
    company_ids = (await session.execute(select(Company.id).order_by(Company.id))).scalars().all()
    for company_id in company_ids:
        if await migrations.is_company_migration_staged(session, company_id):
            continue
        try:
            await movements.settle_open_runs(session, company_id)
        except Exception:
            log.exception("Open production runs of company %s were not settled; retrying on the next start",
                          company_id)


class WorkCenterCreate(BaseModel):
    name: str
    wip_location_id: str | None = None
    labor_rate: FiniteFloat | None = None
    capacity: FiniteFloat | None = None
    hours_per_day: FiniteFloat | None = None


class WorkCenterPatch(BaseModel):
    name: str | None = None
    wip_location_id: str | None = None
    labor_rate: FiniteFloat | None = None
    capacity: FiniteFloat | None = None
    hours_per_day: FiniteFloat | None = None
    is_default: bool | None = None


def _wc_dict(wc: WorkCenter) -> dict:
    return {
        "id": str(wc.id), "name": wc.name,
        "wip_location_id": str(wc.wip_location_id) if wc.wip_location_id else None,
        "labor_rate": wc.labor_rate, "capacity": wc.capacity,
        "hours_per_day": wc.hours_per_day, "is_default": bool(wc.is_default),
    }


def _clean_hours(value) -> float | None:
    """A working day is a positive number of hours. Zero, negative and unparsable
    values store as unset so the board falls back to DEFAULT_HOURS_PER_DAY rather
    than estimating against a nonsense day length."""
    if value is None:
        return None
    try:
        hours = to_float(value)
    except (TypeError, ValueError):
        return None
    return hours if hours > 0 else None


def _wc_conflict(exc: IntegrityError, name: str) -> HTTPException:
    """Tell the two work-center uniqueness violations apart, so the message names
    the actual problem rather than always blaming the name."""
    if "uq_work_center_one_default" in str(exc.orig):
        return HTTPException(status_code=409, detail=t("manufacturing.err_wc_default_taken"))
    return HTTPException(status_code=409, detail=t("manufacturing.err_wc_name_taken", name=name))


async def _unset_other_defaults(session: AsyncSession, company_id, keep_id) -> None:
    """Clear the company's previous default so exactly one survives. Runs in the
    same transaction as the set, with the partial unique index as the backstop."""
    rows = (await session.execute(
        select(WorkCenter).where(
            WorkCenter.company_id == company_id,
            WorkCenter.is_default.is_(True),
            WorkCenter.id != keep_id,
        )
    )).scalars().all()
    for row in rows:
        row.is_default = False
    await session.flush()


def _parse_loc(value: str | None):
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError):
        return None


async def _wip_location(session: AsyncSession, company_id, value: str | None):
    """The work center's WIP location: empty clears it, anything else must name one of the
    company's own locations. A malformed id or another company's location is refused rather
    than stored as no location."""
    if not value:
        return None
    loc_id = _parse_loc(value)
    if loc_id is not None:
        loc_id = (await session.execute(select(Location.id).where(
            Location.id == loc_id, Location.company_id == company_id))).scalar_one_or_none()
    if loc_id is None:
        raise movements.refuse(422, "wip_location_unknown",
                               f"Location {value} is not one of this company's locations. "
                               "Choose a location from Settings > Locations, or leave it empty.", value=value)
    return loc_id


async def _locked_work_center(session: AsyncSession, company_id, wc_id: str) -> WorkCenter:
    """The work center a change applies to, read under the company lock so the change is
    judged and written as one step with no other write to the company in flight."""
    await lock_company(session, company_id)
    wc = await session.get(WorkCenter, _parse_loc(wc_id), populate_existing=True)
    if wc is None or wc.company_id != company_id:
        raise HTTPException(status_code=404, detail=t("manufacturing.err_wc_not_found"))
    return wc


@router.get("/work-centers", openapi_extra={"x-celerp-agent": True}, summary="List the work centers where production happens.")
async def list_work_centers(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = (await session.execute(
        select(WorkCenter).where(WorkCenter.company_id == company_id).order_by(WorkCenter.name)
    )).scalars().all()
    return {"items": [_wc_dict(w) for w in rows], "total": len(rows)}


@router.post("/work-centers", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Add a work center where production happens.")
async def create_work_center(
    payload: WorkCenterCreate,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not payload.name.strip():
        raise HTTPException(status_code=422, detail=t("manufacturing.err_wc_name_required"))
    await lock_company(session, company_id)
    # A company's first center becomes its default, so the board always has a
    # working-day length to read once any center exists.
    wip_location_id = await _wip_location(session, company_id, payload.wip_location_id)
    has_any = (await session.execute(
        select(WorkCenter.id).where(WorkCenter.company_id == company_id).limit(1)
    )).scalars().first()
    wc = WorkCenter(
        company_id=company_id, name=payload.name.strip(), wip_location_id=wip_location_id,
        labor_rate=payload.labor_rate, capacity=payload.capacity,
        hours_per_day=_clean_hours(payload.hours_per_day), is_default=has_any is None,
    )
    session.add(wc)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _wc_conflict(exc, payload.name.strip())
    return {"id": str(wc.id)}


@router.patch("/work-centers/{wc_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Change a work center's name or details.")
async def patch_work_center(
    wc_id: str,
    payload: WorkCenterPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    wc = await _locked_work_center(session, company_id, wc_id)
    fields = payload.model_dump(exclude_unset=True)
    if "name" in fields:
        if not (fields["name"] or "").strip():
            raise HTTPException(status_code=422, detail=t("manufacturing.err_wc_name_required"))
        new_name = fields["name"].strip()
        wc.name = new_name
        # Write the name now: a later read would flush it first, outside the check below.
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise _wc_conflict(exc, new_name)
    if "wip_location_id" in fields:
        wc.wip_location_id = await _wip_location(session, company_id, fields["wip_location_id"])
    if "labor_rate" in fields:
        wc.labor_rate = fields["labor_rate"]
    if "capacity" in fields:
        wc.capacity = fields["capacity"]
    if "hours_per_day" in fields:
        wc.hours_per_day = _clean_hours(fields["hours_per_day"])
    if fields.get("is_default"):
        await _unset_other_defaults(session, company_id, wc.id)
        wc.is_default = True
    # Read the name before committing: a rollback expires the instance, and
    # reloading it to build the error message would be IO in the error path.
    name = (wc.name or "").strip()
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _wc_conflict(exc, name)
    return {"ok": True}


@router.patch("/work-centers/{wc_id}/is_default", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Make a work center the company's default.")
async def set_default_work_center(
    wc_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Make this the company's default work center, clearing the previous one."""
    wc = await _locked_work_center(session, company_id, wc_id)
    await _unset_other_defaults(session, company_id, wc.id)
    wc.is_default = True
    name = wc.name or ""
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _wc_conflict(exc, name)
    return {"ok": True}


@router.delete("/work-centers/{wc_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/manufacturing"}, summary="Delete a work center.")
async def delete_work_center(
    wc_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    wc = await _locked_work_center(session, company_id, wc_id)
    others = (await session.execute(
        select(WorkCenter.id).where(
            WorkCenter.company_id == company_id, WorkCenter.id != wc.id,
        ).limit(1)
    )).scalars().first()
    if others is None:
        raise HTTPException(
            status_code=409,
            detail=t("manufacturing.err_your_only_work_center_add_another"))
    if wc.is_default:
        raise HTTPException(
            status_code=409,
            detail=t("manufacturing.err_default_work_center_set_another_center"))
    await session.delete(wc)
    await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Produced lots
# ---------------------------------------------------------------------------

def _stock_by_product(states: dict[str, dict]) -> tuple[dict[str, float], dict[tuple[str, str], float]]:
    """Stock on hand per product - the product's own quantity and its lots' (see _product_of) -
    split by demand_claim, the rule fulfillment draws by: (free stock by product, reserved stock
    by (product, the document it is reserved to)). Only that document can ship reserved stock;
    stock no document can draw counts nowhere. A quantity held with item.reserved
    (``reserved_quantity``) does not stop fulfillment drawing the lot, so it is free."""
    from celerp_inventory.projections import OWN_RESERVED, demand_claim

    free: dict[str, float] = {}
    held: dict[tuple[str, str], float] = {}
    for item_id, st in states.items():
        holder = st.get("status_doc_id")
        claim = demand_claim(st, holder)
        if claim is None:
            continue
        product, qty = _product_of(item_id, states), float(st.get("quantity") or 0)
        if claim == OWN_RESERVED:
            held[(product, holder)] = held.get((product, holder), 0.0) + qty
        else:
            free[product] = free.get(product, 0.0) + qty
    return free, held


# ---------------------------------------------------------------------------
# Manufacturing order endpoints
# ---------------------------------------------------------------------------

# Canonical run statuses. "incomplete" = everything still needing attention.
# INCOMPLETE_RUN_STATUSES is single-sourced in celerp.services.record_quantities.
_RUN_STATUSES = ("planned", "in_progress", "on_hold", "completed", "cancelled")


@router.get("", openapi_extra={"x-celerp-agent": True}, summary="List production runs, newest first.")
async def list_orders(
    q: str | None = None,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """List production runs, newest first. q matches the run id, description, source document
    (doc number) and output SKUs; `status` filters by canonical status or the pseudo-status
    "incomplete" (planned/in_progress/on_hold); dates filter on creation date.

    Runs are NOT auto-created from documents in the product-centric model; demand lives on the
    To-Make board (GET /manufacturing/to-make) and a run is created when you choose to produce."""
    items = await search_orders(session, company_id, q=q, status=status, date_from=date_from, date_to=date_to)
    return {"items": items, "total": len(items)}


@router.post("", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Create a production run for an item.")
async def create_order(
    payload: MfgOrderCreate,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not payload.description.strip():
        raise HTTPException(status_code=422, detail=t("manufacturing.err_description_required"))
    if len(payload.inputs) == 0:
        raise HTTPException(status_code=409, detail=t("manufacturing.err_no_components"))
    request = _request_of(payload)
    entry = await _emit_order_created(
        session, company_id, f"mfg:{uuid.uuid4()}",
        {**payload.model_dump(exclude_none=True, exclude={"idempotency_key", "quantity"}),
         "inputs": [i.model_dump() for i in payload.inputs]},
        quantity=payload.quantity, request=request, actor_id=user.id,
        location_id=uuid.UUID(payload.location_id) if payload.location_id else None,
        idempotency_key=payload.idempotency_key,
    )
    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id}


@router.get("/{order_id}", openapi_extra={"x-celerp-agent": True}, summary="Read one production run in full, with its materials, output and status.")
async def get_order(
    order_id: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _get_order(session, company_id, order_id)
    return row.state | {"id": row.entity_id}


@router.post("/{order_id}/start", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Start a production run.")
async def start_order(
    order_id: str,
    payload: KeyBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    entry = await movements.transition(session, company_id, user.id, order_id, "start",
                                       {"started_by": str(user.id)}, payload.idempotency_key if payload else None,
                                       at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{order_id}/hold", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Put an active production run on hold.")
async def hold_order(
    order_id: str,
    payload: CancelBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Put an active run on hold (paused). Reversible via /resume."""
    entry = await movements.transition(session, company_id, user.id, order_id, "hold",
                                       {"reason": payload.reason if payload else None},
                                       payload.idempotency_key if payload else None,
                                       at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{order_id}/resume", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Resume a production run that is on hold.")
async def resume_order(
    order_id: str,
    payload: KeyBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Resume an on-hold run (back to In Progress)."""
    entry = await movements.transition(session, company_id, user.id, order_id, "resume",
                                       {"resumed_by": str(user.id)}, payload.idempotency_key if payload else None,
                                       at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{order_id}/schedule", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Set the due date, planned start or priority of a production run.")
async def schedule_order(
    order_id: str,
    payload: ScheduleBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set scheduling fields (due date / planned start / priority) on a run. Only provided keys are
    written; a blank value clears that field. A closed run cannot be rescheduled."""
    data = payload.model_dump(exclude_unset=True, exclude={"idempotency_key"})
    if not data:
        raise HTTPException(status_code=422, detail=t("manufacturing.err_reschedule_no_dates"))
    entry = await movements.transition(session, company_id, user.id, order_id, "schedule", data,
                                       payload.idempotency_key, at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return {"event_id": entry.id}


@router.post("/{order_id}/issue", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Issue materials from stock into a production run.")
async def issue_order(
    order_id: str,
    payload: IssueBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Issue components from stock into a run. Partial issues are allowed; omitting `items`
    issues everything still outstanding. Issuing auto-advances a planned run to In Progress."""
    items = [i.model_dump() for i in payload.items] if (payload and payload.items) else None
    result = await movements.issue(session, company_id, user.id, order_id, items,
                                   payload.idempotency_key if payload else None,
                                   at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/return", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Return issued materials from a production run to stock.")
async def return_order_materials(
    order_id: str,
    payload: ReturnBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Return issued components to the lots they came from, at the value they were issued at.
    Omitting `items` returns everything issued."""
    items = [i.model_dump() for i in payload.items] if (payload and payload.items) else None
    result = await movements.return_materials(session, company_id, user.id, order_id, items,
                                              payload.idempotency_key if payload else None,
                                              at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/undo-receipt", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Take back finished goods a production run received while they are unchanged.")
async def undo_order_receipt(
    order_id: str,
    payload: UndoReceiptBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Take back a lot this run received, while it is exactly as the run left it."""
    result = await movements.undo_receipt(session, company_id, user.id, order_id, payload.lot_item_id,
                                          payload.idempotency_key, at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/reopen", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Reopen a completed production run, reversing what completing it did.")
async def reopen_order(
    order_id: str,
    payload: KeyBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reopen a completed run, reversing what completing it did."""
    result = await movements.reopen(session, company_id, user.id, order_id,
                                    payload.idempotency_key if payload else None,
                                    at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/receive", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Receive finished goods from a production run into stock.")
async def receive_order(
    order_id: str,
    payload: ReceiveBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Receive finished goods from a run as a discrete lot under the product. Omitting
    `quantity` receives everything still outstanding; a run without extras completes once fully
    received, and a run with extras stays open until Complete receives them."""
    result = await movements.receive(session, company_id, user.id, order_id,
                                     payload.quantity if payload else None,
                                     payload.idempotency_key if payload else None,
                                     at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/complete", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Complete a production run, issuing any remaining materials and receiving the product and any extra outputs.")
async def complete_order(
    order_id: str,
    payload: CompleteBody | None = None,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Finish a run now: issue any outstanding components, receive the product and each extra
    still to come, and close.

    This is the one-tap close used by the product hub's Complete action; each output lands as a
    discrete lot under its own item, never a nameless throwaway item.
    """
    details = payload.model_dump(exclude={"idempotency_key"}) if payload else {}
    result = await movements.complete(session, company_id, user.id, order_id, details,
                                      payload.idempotency_key if payload else None,
                                      at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.get("/{order_id}/reconcile", openapi_extra={"x-celerp-agent": True}, summary="Show why a production run needs reconciling and the materials involved.")
async def reconcile_needs(
    order_id: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Why a run needs reconciling, the components whose value reconciling it records, the
    output an older release already received from it, which takes its share of that value,
    the quantity it recorded as received without making any stock, and what each inventory
    account holds beyond its stock on hand."""
    row = await _get_order(session, company_id, order_id)
    held = await movements.still_held(session, company_id, order_id, row.state)
    items = {i: await session.get(Projection, {"company_id": company_id, "entity_id": i}) for i in sorted(held)}
    received = await movements.legacy_output(session, company_id, order_id, row.state) or []
    return {"reason": row.state.get("wip_unresolved"),
            "rooms": await movements.reconcile_rooms(session, company_id),
            "unlotted": max(await movements.unlotted(session, company_id, order_id, row.state) or 0.0, 0.0),
            "components": [{"item_id": i, "quantity": held[i][0], "sku": (r.state or {}).get("sku") if r else None,
                            "name": (r.state or {}).get("name") if r else None} for i, r in items.items()],
            "received": [{"lot_item_id": r["lot_item_id"], "quantity": r["quantity"], "value": str(r["value"]),
                          "sku": ((await session.get(Projection, {"company_id": company_id,
                                                                  "entity_id": r["lot_item_id"]})).state or {}).get("sku")}
                         for r in received]}


@router.post("/{order_id}/reconcile", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Record the value of the materials in a production run whose history cannot prove it.")
async def reconcile_order(
    order_id: str,
    payload: ReconcileBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    __: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Record the value of the materials in a run whose history cannot prove it, and the
    account that value comes off, so the run can carry on."""
    result = await movements.reconcile(session, company_id, user.id, order_id,
                                       [c.model_dump() for c in payload.components], payload.account,
                                       payload.idempotency_key, at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/repair-output", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Repair what an older version recorded about a production run's output.")
async def repair_order_output(
    order_id: str,
    payload: RepairOutputBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Put right what an older release recorded about a run's output, so it can be unwound
    or carry on."""
    result = await movements.repair_output(session, company_id, user.id, order_id, payload.output_item_id,
                                           payload.idempotency_key, at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return result


@router.post("/{order_id}/cancel", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Cancel a production run that holds no materials or output.")
async def cancel_order(
    order_id: str,
    payload: CancelBody,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_manufacturing"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Cancel a run that holds no materials or output."""
    entry = await movements.cancel(session, company_id, user.id, order_id, payload.reason, payload.idempotency_key,
                                   at=datetime.now(timezone.utc).isoformat())
    await session.commit()
    return {"event_id": entry.id}


# ---------------------------------------------------------------------------
# Module entry point
# ---------------------------------------------------------------------------

def setup_api_routes(app) -> None:
    """Called by the module loader to register manufacturing routes."""
    app.include_router(router)
