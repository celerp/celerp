# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""What a company under a tax authority obligation needs before it issues: the module
running, a usable credential when the module takes one, the approved and authorized
version, the start-up fiscal check passing and a branch permit in force, each open item
naming its next step and the page that resolves it. Beside it, the module's rule changes
still to come and the authority ranges running out. The issue guard
(``celerp.compliance.guard``) refuses on the same checks."""
from __future__ import annotations

from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from celerp.compliance import APPROVAL_PATH, CREDENTIALS_PATH, SETTINGS_PATH, credentials, entries, gate, obligation, records
from celerp.compliance.guard import version_refusal
from celerp.models.company import Company
from celerp.modules.boundary import is_running
from celerp.modules.keyed_slot import manifest_of
from celerp.services.business_time import business_today
from ui.i18n import t

def _item(key: str, problem: str | None, link: str) -> dict:
    return {"key": key, "ready": problem is None, "message": problem, "link": link}


async def _credential(session: AsyncSession, company_id, module: str) -> dict:
    if not any(entries.keys_of(module, kind) for kind in credentials.CREDENTIAL_KINDS):
        return _item("credential", None, CREDENTIALS_PATH)
    held = [row for row in await credentials.listing(session, company_id) if row["module"] == module]
    if any(row["status"] is None for row in held):
        return _item("credential", None, CREDENTIALS_PATH)
    if held:
        return _item("credential", t("compliance.check_credential_unusable", status=held[0]["status"],
                                     label=held[0]["label"]), f"{CREDENTIALS_PATH}#credential-{held[0]['handle']}")
    return _item("credential", t("compliance.check_credential", module=module), CREDENTIALS_PATH)


async def _approval(session: AsyncSession, company_id, module: str, version: str) -> dict:
    found = await records.rows(session, company_id, module)
    if version and await version_refusal(session, company_id, module, version, found) is None \
            and records.has_authorization(found, version):
        return _item("approval", None, APPROVAL_PATH)
    return _item("approval", t("compliance.check_approval", module=module, version=version or "--"), APPROVAL_PATH)


def _permits(settings: dict, day: date) -> dict:
    in_force = [b for b in obligation.branches(settings)
                if date.fromisoformat(b["permit"]["from"]) <= day
                and not (b["permit"]["to"] and day > date.fromisoformat(b["permit"]["to"]))]
    return _item("permits", None if in_force else t("compliance.check_permits"), f"{SETTINGS_PATH}#branch-add")


def rule_changes(module: str, day: date) -> list[dict]:
    """The module's rule changes coming into force after ``day``, soonest first."""
    return sorted((c for c in manifest_of(module).get("rule_changes") or [] if date.fromisoformat(c["effective"]) > day),
                  key=lambda c: c["effective"])


def _ending_ranges(settings: dict, day: date) -> list[dict]:
    """Authority number ranges running out; none while Documents, which numbers from them, is
    not running."""
    if not is_running("celerp-docs"):
        return []
    from celerp_docs.sequences import ending_ranges
    return ending_ranges(settings, day)


async def checklist(session: AsyncSession, company: Company) -> dict:
    """``{ready, items, rule_changes, ranges}`` for the company's obligation; no items and not
    ready when it has none."""
    settings = company.settings or {}
    day = business_today(settings.get("timezone"))
    ob = obligation.named(settings)
    if ob is None:
        return {"ready": False, "items": [], "rule_changes": [], "ranges": []}
    module = ob["module"]
    version = entries.module_version(module)
    items = [
        _item("module", None if version else t("compliance.check_module", module=module), "/modules"),
        await _credential(session, company.id, module),
        await _approval(session, company.id, module, version),
        _item("fixtures", t("compliance.startup_check_failed") if gate.STARTUP else None, "/modules"),
        _permits(settings, day),
    ]
    return {"ready": all(i["ready"] for i in items), "items": items,
            "rule_changes": rule_changes(module, day), "ranges": _ending_ranges(settings, day)}
