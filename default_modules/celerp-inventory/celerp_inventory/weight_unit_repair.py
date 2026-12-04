# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""One-time repair of the stored weight on items sold by a weight unit.

An item sold by a weight unit shows its quantity as its net weight, in its sell unit
(units.item_net_weight). An earlier release could leave the stored weight unit behind when
the sell unit changed or a transform made the item, so the item showed carats while it
stored grams. Every write now stores what the item shows (engine._seal_net_weight); this
pass gives each item an earlier release left behind the same fields, as an item.updated in
its history. Only a stale number, a missing weight or a unit that is not a weight unit is
corrected: an item that stores its weight in another weight unit (2 gram on an item sold by
the carat, as an earlier sell-unit change could leave it) cannot be read in the sell unit
(units.net_weight_in_other_unit), so it is never written, only named with its stored weight
for a person to check. Each company is told once (notify_once) how many items were
corrected, which could not be, and which to check.

Runs at startup, gated by a marker set only once no company holds such an item: a company
staged for a migration, an item the repair is refused for (a lot held on a memo refuses a
change to its measures) and an item whose write failed for another reason (the database
dropped it) all leave the marker unset, so every start retries them until they are
repaired. Each item is repaired in its own savepoint, so one that fails is rolled back
alone. A refused item is named in the notice (notify_once: a repeated start with the same
item refused tells nothing new); a failed write is logged, never named, and retried. An
item to check holds no marker: no start can correct it, only a person, and it is told once. A
restored company (on_company_restored) keeps the history its backup holds, verbatim: its
items are never written, their weights are what the rebuild derives under current rules, and
each item's next edit stores its quantity as its weight (engine._seal_net_weight); only the
items to check are named. The idempotency key carries the item's version, so a later repair
of the same item is a new write. The hooks never raise, so neither a start nor a restore is
held back by them.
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
    ("check", "one"): "notice.weight_unit_repair.check_one",
    ("check", "many"): "notice.weight_unit_repair.check_many",
}


def _check_label(state: dict, entity_id: str) -> str:
    """The item named for a person to check, with the weight it stores ("SKU (2 gram)")."""
    from celerp.services.units import plain_number

    weight = state.get("weight")
    try:
        weight = plain_number(float(weight))
    except (TypeError, ValueError, OverflowError):
        pass
    return f"{lot_label(state, entity_id)} ({weight} {state.get('weight_unit')})"


def _stale_fields(state: dict, unit_map: dict) -> dict:
    """The weight fields the item stores that differ from the ones it shows, as fields_changed."""
    from celerp.services.units import net_weight_fields

    return {key: {"old": state.get(key), "new": value}
            for key, value in net_weight_fields(state, unit_map).items() if state.get(key) != value}


async def repair_weight_units(session: AsyncSession) -> dict:
    """Store the shown weight and unit on every weight-sold item that holds others. Caller commits.
    Every company's lock is taken first, in rank order (company_lock.lock_company), so no
    company lock is ever waited on while another company's item rows are held."""
    from celerp.migrations._data_reconcile import get_meta, set_meta
    from celerp.models.company import Company
    from celerp.services.company_lock import lock_company

    conn = await session.connection()
    if await conn.run_sync(lambda c: get_meta(c, WEIGHT_UNIT_REPAIR_KEY)):
        return {"repaired": 0, "left": 0, "staged": 0}

    repaired = left = staged = 0
    companies = (await session.execute(select(Company).order_by(Company.id))).scalars().all()
    if companies:
        await lock_company(session, *(company.id for company in companies))
    for company in companies:
        result = await _repair_company(session, company)
        if result is None:
            staged += 1
            continue
        repaired += result[0]
        left += result[1]

    if not staged and not left:
        await conn.run_sync(lambda c: set_meta(c, WEIGHT_UNIT_REPAIR_KEY, "done"))
    if repaired or left or staged:
        log.info("Repaired the stored weight unit of %d item(s); %d left, %d company(ies) staged for a "
                 "migration%s", repaired, left, staged,
                 " (marker left unset; the next start retries)" if left or staged else "")
    return {"repaired": repaired, "left": left, "staged": staged}


async def _repair_company(session: AsyncSession, company, correct: bool = True) -> tuple[int, int] | None:
    """Repair the company's stale items: (corrected, left unrepaired), or None while it is
    staged for a migration. Tells the company what was corrected, what was refused and what to
    check. With ``correct`` false (a restore) nothing is written: only the items to check are named."""
    from fastapi import HTTPException

    from celerp.models.projections import Projection
    from celerp.services.migrations import is_company_migration_staged
    from celerp.services.units import build_unit_map, net_weight_in_other_unit, settings_units

    unit_map = build_unit_map(settings_units(company.settings))
    weight_units = [name for name, unit in unit_map.items() if unit.get("unit_type") == "weight"]
    rows = (await session.execute(
        select(Projection.entity_id, Projection.state)
        .where(Projection.company_id == company.id, Projection.entity_type == "item",
               Projection.state["sell_by"].as_string().in_(weight_units))
        .order_by(Projection.entity_id)
    )).all()
    check = [_check_label(state, entity_id) for entity_id, state in rows
             if net_weight_in_other_unit(state or {}, unit_map)]
    stale = {entity_id: state for entity_id, state in rows if correct
             and not net_weight_in_other_unit(state or {}, unit_map) and _stale_fields(state or {}, unit_map)}
    if not stale and not check:
        return 0, 0
    if await is_company_migration_staged(session, company.id):
        return None
    corrected, refused, failed = 0, [], 0
    for entity_id, state in stale.items():
        try:
            async with session.begin_nested():
                row = await session.get(Projection, {"company_id": company.id, "entity_id": entity_id})
                changed = _stale_fields(row.state or {}, unit_map)
                if not changed or net_weight_in_other_unit(row.state or {}, unit_map):
                    continue
                await emit_event(
                    session, company_id=company.id, entity_id=entity_id, entity_type="item",
                    event_type="item.updated", data={"fields_changed": changed},
                    actor_id=None, location_id=None, source="system",
                    idempotency_key=f"weight-unit-repair:{entity_id}:{row.version}",
                )
        except HTTPException as exc:
            refused.append(lot_label(state or {}, entity_id))
            log.warning("The stored weight unit of item %s was not corrected: %s", entity_id, exc.detail)
            continue
        except Exception:
            failed += 1
            log.exception("Correcting the stored weight unit of item %s failed; the next start retries", entity_id)
            continue
        corrected += 1
    await _notify(session, company.id, corrected, refused, check)
    return corrected, len(refused) + failed


async def _notify(session: AsyncSession, company_id, corrected: int, skipped: list[str],
                  check: list[str]) -> None:
    """Tell the company once what the repair did: how many items it corrected, where to see
    them, each item it could not correct and each item a person has to check. Each sentence
    is a keyed message, so the bell shows it in the reader's language. Nothing corrected,
    skipped or to check (every stale row re-read clean) is nothing to tell: no notice."""
    if not corrected and not skipped and not check:
        return
    from celerp.accounting_roles import catalog_refusal
    from celerp.notifications.service import notify_once
    from ui.i18n import t

    def part(key: str, count: int, **params) -> dict:
        return catalog_refusal(_PARTS[key, "one" if count == 1 else "many"], count=count, **params)

    parts = ([part("corrected", corrected)] if corrected else []) + \
            ([part("skipped", len(skipped), items=", ".join(skipped))] if skipped else []) + \
            ([part("check", len(check), items=", ".join(check))] if check else [])
    await notify_once(session, company_id, "system", t(f"{_NOTICE}.title", "en"),
                      " ".join(p["message"] for p in parts), action_url="/inventory",
                      i18n={"title": f"{_NOTICE}.title", "body": f"{_NOTICE}.body", "params": {"parts": parts}})


async def weight_unit_repair_hook(*, session: AsyncSession) -> None:
    try:
        await repair_weight_units(session)
    except Exception:
        log.exception("Repairing stored weight units failed; the next start retries")


async def repair_restored_company(*, session: AsyncSession, company_id) -> None:
    """on_company_restored: name the restored company's items to check, writing nothing, so it
    keeps the history its backup holds (a failure is rolled back alone and logged)."""
    from celerp.models.company import Company

    try:
        async with session.begin_nested():
            await _repair_company(session, await session.get(Company, company_id), correct=False)
    except Exception:
        log.exception("Naming the items to check of restored company %s failed", company_id)
