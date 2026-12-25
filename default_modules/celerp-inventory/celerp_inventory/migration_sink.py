# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Migration sink for items and inventory positions.

Items are written by the same writer as the item batch import route; opening
positions and adjustments by the same quantity service as the item adjust route.
Stock the source keeps apart from its item (a lot, or the stock at another location)
is an item of its own, linked to the item as stock of it, as a lot is in Celerp.
A position carries its goods cost with its quantity but never posts to the
ledger: the source's inventory value arrives through its journals and documents.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select

from celerp.events.engine import find_event_by_idempotency
from celerp.accounting_roles import catalog_refusal
from celerp.importers.results import RecordOutcome, row_refusal
from celerp.importers.schema import (
    CIFInventoryAdjustment,
    CIFItem,
    CIFSourceRecord,
    ReconciliationExpectations,
    ReconciliationMeasure,
)
from celerp.importers.sinks import DestinationMeasurement, SinkBatchResult, SinkContext
from celerp.models.company import Location
from celerp.models.projections import Projection
from celerp.services.migration_core_sink import (
    acting_member,
    deterministic_id,
    import_prepared,
    mapped_targets,
    sink_result,
)
from celerp.services.money import money_total, to_float, to_stored_float, to_decimal
from celerp.services.provisioning import ensure_default_location
from celerp.services.units import build_unit_map, get_company_units, is_weight_unit
from celerp_inventory import services
from celerp_inventory.services import BatchImportRequest, ImportRecord

ITEM = "item"
LOCATION = "location"
# Item projection field each measure reads.
_MEASURED = {
    ReconciliationMeasure.INVENTORY_QUANTITY: "quantity",
    ReconciliationMeasure.INVENTORY_VALUE: "cost_total",
}


class InventoryMigrationSink:
    key = "celerp-inventory"
    groups = frozenset({"items", "inventory_adjustments"})
    batch_size = 500

    async def import_batch(self, context: SinkContext, records: Sequence[CIFSourceRecord]) -> SinkBatchResult:
        if all(isinstance(r, CIFItem) for r in records):
            return sink_result(records, await _import_items(context, records), ITEM)
        return sink_result(records, await _import_adjustments(context, records), ITEM)

    async def reconcile(
        self, context: SinkContext, expectations: ReconciliationExpectations
    ) -> list[DestinationMeasurement]:
        """Quantity on hand and goods cost per item: its own and that of each item the migration
        imported as stock of it (a lot, or its stock elsewhere). Lots a document made later, such as
        the units it sold, are the document's to measure."""
        wanted = [e for e in expectations.expectations if e.measure in _MEASURED]
        items = await mapped_targets(context, ITEM, [e.key for e in wanted])
        ids = sorted(set(items.values()))
        rows = (await context.session.execute(select(Projection).where(
            Projection.company_id == context.company_id,
            Projection.entity_id.in_(ids),
        ))).scalars().all() if ids else []
        totals: dict[tuple[str, str], Decimal] = {}
        for row in rows:
            state = row.state or {}
            for item_id in {row.entity_id, state.get("catalog_item_id")} & set(ids):
                for field in _MEASURED.values():
                    totals[(item_id, field)] = money_total((totals.get((item_id, field), Decimal(0)), to_decimal(state.get(field) or 0)))
        return [DestinationMeasurement(e.measure, e.key, e.currency,
                                       totals.get((items[e.key], _MEASURED[e.measure]), Decimal(0)))
                for e in wanted if e.key in items]


# ── Items ─────────────────────────────────────────────────────────────────────

async def _import_items(context: SinkContext, items: Sequence[CIFItem]) -> list[RecordOutcome]:
    member = await acting_member(context)
    locations = (await context.session.execute(
        select(Location).where(Location.company_id == context.company_id)
    )).scalars().all()
    by_name = {loc.name: str(loc.id) for loc in locations}
    default = None
    if any(not item.location_name for item in items):
        default = str((await ensure_default_location(context.session, context.company_id)).id)
    # Source id -> Celerp id of each item another can be stock of: in this batch, or imported before it.
    products = {i.source_external_id: _entity_id(context, i) for i in items if not i.product_external_id}
    products.update(await mapped_targets(context, ITEM, [i.product_external_id for i in items
                                                         if i.product_external_id not in products]))
    unit_map = build_unit_map(await get_company_units(context.session, context.company_id))
    prepared = [_item_record(context, item, by_name, default, products, unit_map) for item in items]
    # The key a connector of the source finds an item by, when the source gave its own id for it.
    connector_keys = {_entity_id(context, i): i.metadata["idempotency_key"]
                      for i in items if i.metadata.get("idempotency_key")}

    async def write(ready: list[ImportRecord]):
        outcome, _batch_id = await services.write_import_batch(
            context.session, context.company_id, member.user, member.role, member.settings,
            BatchImportRequest(records=ready, filename="migration"), connector_keys=connector_keys,
        )
        return outcome

    return await import_prepared(prepared, write)


def _item_record(
    context: SinkContext, item: CIFItem, by_name: dict[str, str], default: str | None, products: dict[str, str],
    unit_map: dict[str, dict],
) -> ImportRecord | dict:
    label = catalog_refusal("migration.label.item", ref=item.name)
    if item.product_external_id and item.product_external_id not in products:
        return catalog_refusal("migration.record.stock_of_not_imported", label=label, product=item.product_external_id)
    if item.location_name:
        location_id = by_name.get(item.location_name)
        if location_id is None:
            return catalog_refusal("migration.record.location_missing", label=label, location=item.location_name)
    else:
        location_id = default
    sell_by = item.weight_unit if item.sell_by == "weight" else (item.sell_by or item.unit or "piece")
    # The item is born with quantity 0: its opening position and adjustments bring the quantity.
    # Sold by a weight unit, its weight in that unit is its quantity (units.net_weight_fields),
    # recorded by the item event writer as each adjustment lands, so the record states no other.
    # A weight in another unit stays, a measurement of its own for the writer to judge.
    weight_is_quantity = is_weight_unit(sell_by, unit_map) and item.weight_unit in (None, sell_by)
    data = {
        "sku": item.sku,
        "name": item.name,
        "description": item.description,
        "quantity": 0,
        "status": item.status,
        "sell_by": sell_by,
        "weight": float(item.weight) if item.weight is not None and not weight_is_quantity else None,
        "weight_unit": item.weight_unit,
        "category": item.category,
        "barcode": item.barcode,
        "batch_no": item.batch_no,
        "catalog_item_id": products[item.product_external_id] if item.product_external_id else None,
        "location_id": location_id,
        "attributes": dict(item.attributes),
        "retail_price": to_float(item.retail_price) if item.retail_price is not None else None,
        "wholesale_price": to_float(item.wholesale_price) if item.wholesale_price is not None else None,
        "cost_price": to_float(item.cost_per_unit) if item.cost_per_unit is not None else None,
        "cost_total": to_float(item.total_cost) if item.cost_per_unit is None and item.total_cost is not None else None,
    }
    return ImportRecord(
        entity_id=_entity_id(context, item),
        event_type="item.created",
        data={k: v for k, v in data.items() if v not in (None, "", {})},
        source="migration",
        idempotency_key=context.idempotency_key(item, "created"),
    )


def _entity_id(context: SinkContext, item: CIFItem) -> str:
    return f"item:{deterministic_id(context, item.source_type, item.source_external_id)}"


# ── Opening positions and adjustments ─────────────────────────────────────────

async def _import_adjustments(context: SinkContext, records: Sequence[CIFSourceRecord]) -> list[RecordOutcome]:
    adjustments = [r for r in records if isinstance(r, CIFInventoryAdjustment)]
    items = await mapped_targets(context, ITEM, [a.item_external_id for a in adjustments])
    locations = await mapped_targets(context, LOCATION, [a.location_external_id for a in adjustments])
    outcomes = []
    for record in records:
        if not isinstance(record, CIFInventoryAdjustment):
            outcomes.append(RecordOutcome("", "rejected", catalog_refusal("migration.record.wrong_group", record_type=type(record).__name__)))
            continue
        outcomes.append(await _adjust(context, record, items, locations))
    return outcomes


async def _adjust(
    context: SinkContext,
    record: CIFInventoryAdjustment,
    items: dict[str, str],
    locations: dict[str, str],
) -> RecordOutcome:
    session = context.session
    label = catalog_refusal("migration.label.item", ref=record.item_external_id)
    item_id = items.get(record.item_external_id)
    if item_id is None:
        return RecordOutcome("", "rejected", catalog_refusal("migration.record.not_imported", label=label))
    key = context.idempotency_key(record, "adjusted")
    if await find_event_by_idempotency(session, context.company_id, key) is not None:
        return RecordOutcome(item_id, "skipped")
    row = await session.get(Projection, (context.company_id, item_id))
    state = row.state or {}
    if record.location_external_id:
        location_id = locations.get(record.location_external_id)
        if location_id is None or location_id != str(state.get("location_id") or ""):
            return RecordOutcome("", "rejected", catalog_refusal(
                "migration.record.one_location", label=label, location=record.location_external_id))
    opening = record.kind == "opening"
    current = Decimal(str(state.get("quantity") or 0))
    new_qty = record.quantity if opening else current + record.quantity
    if new_qty < 0:
        return RecordOutcome("", "rejected", catalog_refusal("migration.record.negative_quantity", label=label))
    data = {"new_qty": float(new_qty), "prior_qty": to_float(current), "reason": f"Migration {record.kind}"}
    if opening and record.value is not None:
        data["cost_base"] = to_stored_float(record.value)
    elif record.value is not None:
        data.update(services.topped_up_cost(state, to_stored_float(record.value)))
    try:
        await services.adjust_item_quantity(
            session, context.company_id, context.user_id, item_id, data,
            source="migration", idempotency_key=key,
        )
    except Exception as exc:
        return RecordOutcome("", "failed", row_refusal(label, exc))
    return RecordOutcome(item_id, "created")


SINK = InventoryMigrationSink()
