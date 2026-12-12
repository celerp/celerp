# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The work a module leaves open when a company turns it off (the turn_off_preflight slot).

Blocking items refuse turning the module off, naming them; listed items are shown beside
Turn off and kept for when the module is on again. A tax authority obligation in force or
starting later blocks turning off the compliance module it names.
"""
from __future__ import annotations


async def outstanding(session, company_id, module: str) -> dict:
    """{"blocking": [...], "listed": [...]}, each item {"label", "href"}: the obligation
    naming the module, then the module's own preflight; both empty when neither has any."""
    from celerp.compliance import SETTINGS_PATH, obligation
    from celerp.models.company import Company
    from celerp.modules.slots import get as get_slot, resolve_handler
    from celerp.services.business_time import business_today
    from ui.i18n import t

    found = {"blocking": [], "listed": []}
    settings = (await session.get(Company, company_id)).settings or {}
    ob = obligation.not_ended(settings, business_today(settings.get("timezone")))
    if ob is not None and ob["module"] == module:
        found["blocking"].append({"label": t("compliance.turn_off_obligation", country=ob["country"], start=ob["from"]),
                                  "href": SETTINGS_PATH})
    for entry in get_slot("turn_off_preflight"):
        if entry["_module"] != module:
            continue
        result = await resolve_handler(entry["handler"])(session=session, company_id=company_id)
        for kind in found:
            found[kind] += result.get(kind) or []
    return found
