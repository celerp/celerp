# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""One-time repair of the stored weight on items sold by a weight unit.

An item sold by a weight unit shows its quantity as its net weight, in its sell unit
(units.item_net_weight). An earlier release could leave the stored weight unit behind when
the sell unit changed or a transform made the item, so the item showed carats while it
stored grams. Every write now stores what the item shows (engine._seal_net_weight); this
pass gives each item an earlier release left behind the same fields, as an item.updated in
its history. Each company is told once (notify_once) how many items were corrected and
which could not be.

Runs at startup, gated by a marker so it runs once per database. A company staged for a
migration is skipped and waits for a later start. Each item is repaired in its own
savepoint: one that fails (a lot held on a memo refuses a change to its measures) is rolled
back alone, named in the notice and left for its next edit, which stores the fields
(engine._seal_net_weight); it never holds the marker back. The idempotency key carries the
item's version, so a later repair of the same item is a new write. The hook never raises,
so the module is never held back by it.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.events.engine import emit_event
from celerp.services.goods_cost import lot_label

log = logging.getLogger(__name__)

WEIGHT_UNIT_REPAIR_KEY = "weight_unit_repair"
_NOTICE = "notice.weight_unit_repair"
# Each sentence of the notice, by what it reports and whether it counts one item or many.
_PARTS = {
    ("corrected", "one"): "notice.weight_unit_repair.corrected_one",
    ("corrected", "many"): "notice.weight_unit_repair.corrected_many",
    ("skipped", "one"): "notice.weight_unit_repair.skipped_one",
    ("skipped", "many"): "notice.weight_unit_repair.skipped_many",
}


def _stale_fields(state: dict, unit_map: dict) -> dict:
    """The weight fields the item stores that differ from the ones it shows, as fields_changed."""
    from celerp.services.units import net_weight_fields

    return {key: {"old": state.get(key), "new": value}
            for key, value in net_weight_fields(state, unit_map).items() if state.get(key) != value}


async def repair_weight_units(session: AsyncSession) -> dict:
    """Store the shown weight and unit on every weight-sold item that holds others. Caller commits."""
    from celerp.migrations._data_reconcile import get_meta, set_meta
    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from celerp.services.migrations import is_company_migration_staged
    from celerp.services.units import build_unit_map, settings_units

    conn = await session.connection()
    if await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY)):
        return {"repaired": 0, "failed": 0, "staged": 0}

    repaired = failed = staged = 0
    for company in (await session.execute(select(Company).order_by(Company.id))).scalars().all():
        unit_map = build_unit_map(settings_units(company.settings))
        weight_units = [name for name, unit in unit_map.items() if unit.get("unit_type") == "weight"]
        rows = (await session.execute(
            select(Projection.entity_id, Projection.state)
            .where(Projection.company_id == company.id, Projection.entity_type == "item",
                   Projection.state["sell_by"].as_string().in_(weight_units))
            .order_by(Projection.entity_id)
        )).all()
        stale = {entity_id: state for entity_id, state in rows if _stale_fields(state or {}, unit_map)}
        if not stale:
            continue
        if await is_company_migration_staged(session, company.id):
            staged += 1
            continue
        corrected, skipped = 0, []
        for entity_id, state in stale.items():
            try:
                async with session.begin_nested():
                    row = await session.get(Projection, {"company_id": company.id, "entity_id": entity_id})
                    changed = _stale_fields(row.state or {}, unit_map)
                    if not changed:
                        continue
                    await emit_event(
                        session, company_id=company.id, entity_id=entity_id, entity_type="item",
                        event_type="item.updated", data={"fields_changed": changed},
                        actor_id=None, location_id=None, source="system",
                        idempotency_key=f"weight-unit-repair:{entity_id}:{row.version}",
                    )
            except Exception as exc:
                skipped.append(lot_label(state or {}, entity_id))
                log.warning("Could not correct the stored weight unit of item %s: %s", entity_id, exc)
                continue
            corrected += 1
        await _notify(session, company.id, corrected, skipped)
        repaired += corrected
        failed += len(skipped)

    if not staged:
        await conn.run_sync(lambda c: set_meta(c, WEIGHT_UNIT_REPAIR_KEY, "done"))
    if repaired or failed or staged:
        log.info("Repaired the stored weight unit of %d item(s); %d could not be, %d company(ies) staged for a "
                 "migration%s", repaired, failed, staged, " (marker left unset; the next start retries)" if staged else "")
    return {"repaired": repaired, "failed": failed, "staged": staged}


async def _notify(session: AsyncSession, company_id, corrected: int, skipped: list[str]) -> None:
    """Tell the company once what the repair did: how many items it corrected, where to see
    them, and each item it could not correct. Each sentence is a keyed message, so the bell
    shows it in the reader's language. Nothing corrected and nothing skipped (every stale row
    re-read clean) is nothing to tell: no notice."""
    if not corrected and not skipped:
        return
    from celerp.accounting_roles import catalog_refusal
    from celerp.notifications.service import notify_once
    from ui.i18n import t

    def part(key: str, count: int, **params) -> dict:
        return catalog_refusal(_PARTS[key, "one" if count == 1 else "many"], count=count, **params)

    parts = ([part("corrected", corrected)] if corrected else []) + \
            ([part("skipped", len(skipped), items=", ".join(skipped))] if skipped else [])
    await notify_once(session, company_id, "system", t(f"{_NOTICE}.title", "en"),
                      " ".join(p["message"] for p in parts), action_url="/inventory",
                      i18n={"title": f"{_NOTICE}.title", "body": f"{_NOTICE}.body", "params": {"parts": parts}})


async def weight_unit_repair_hook(*, session: AsyncSession) -> None:
    try:
        await repair_weight_units(session)
    except Exception:
        log.exception("Repairing stored weight units failed; the next start retries")
