# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A company's tax authority obligation: the ``tax_compliance`` settings key,
``{obligation: {country, module, from, to}, branches: [{branch_id, location_id, pos,
permit: {reference, scope, from, to}}]}``, written whole against the digest of the value read.
The one reader every other part (issue guard, checklist, records, module turn-off) goes through."""
from __future__ import annotations

import uuid
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.localization.identity import iso_day
from celerp.localization.taxcodes import list_fingerprint
from celerp.models.company import Company, Location
from celerp.modules import slots

KEY = "tax_compliance"
POS_MAX = 64
REFERENCE_MAX = 100
SCOPE_MAX = 200
# The types whose issue a tax authority governs while the company's obligation is in force.
GOVERNED_TYPES = frozenset({"invoice", "credit_note"})


def value(settings: dict | None) -> dict:
    """The stored key, ``{}`` when the company has never had an obligation."""
    return (settings or {}).get(KEY) or {}


def digest(settings: dict | None) -> str:
    return list_fingerprint(value(settings))


def named(settings: dict | None) -> dict | None:
    """The obligation as stored, whatever its dates."""
    return value(settings).get("obligation")


def in_force(settings: dict | None, day: date) -> dict | None:
    """The obligation when ``day`` falls within its dates, else None."""
    ob = named(settings)
    if ob is None or day < date.fromisoformat(ob["from"]) or (ob["to"] and day > date.fromisoformat(ob["to"])):
        return None
    return ob


def governs(settings: dict | None, doc_type: str | None, day: date) -> dict | None:
    """The obligation governing the issue of a ``doc_type`` document on ``day``, else None."""
    return in_force(settings, day) if doc_type in GOVERNED_TYPES else None


def not_ended(settings: dict | None, day: date) -> dict | None:
    """The obligation when it is in force on ``day`` or starts later."""
    ob = named(settings)
    return ob if ob is not None and not (ob["to"] and day > date.fromisoformat(ob["to"])) else None


def branches(settings: dict | None) -> list[dict]:
    return list(value(settings).get("branches") or [])


def doc_branch(settings: dict | None, state: dict) -> str | None:
    """The branch a document is issued under: the one branch at the location it is issued
    from, None when no branch, or more than one point of sale, is at that location."""
    found = [b["branch_id"] for b in branches(settings) if b["location_id"] == str(state.get("from_location_id") or "")]
    return found[0] if len(found) == 1 else None


def modules() -> list[str]:
    """The running modules that fill the tax compliance slot, the ones an obligation can name."""
    return sorted({e["_module"] for e in slots.get(KEY) if e.get("_module")})


def has_entries(module: str) -> bool:
    return module in modules()


def _refuse(key: str, /, field: str, **params) -> None:
    raise HTTPException(status_code=422, detail=catalog_refusal(key, field=field, **params))


def _day(raw, field: str, *, required: bool) -> str | None:
    if raw is None and not required:
        return None
    try:
        return iso_day(raw).isoformat()
    except ValueError:
        _refuse("compliance.err_date", field)


def _dates(raw: dict, prefix: str = "") -> tuple[str, str | None]:
    start = _day(raw.get("from"), prefix + "from", required=True)
    end = _day(raw.get("to"), prefix + "to", required=False)
    if end is not None and end < start:
        _refuse("compliance.err_date_order", prefix + "to")
    return start, end


def _obligation(raw, settings: dict) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _refuse("compliance.err_obligation", "obligation")
    country = settings.get("country") or ""
    if raw.get("country") != country:
        _refuse("compliance.err_obligation_country", "country", country=country)
    module = raw.get("module")
    if not isinstance(module, str) or not has_entries(module):
        _refuse("compliance.err_obligation_module", "module", module=str(module))
    start, end = _dates(raw)
    return {"country": country, "module": module, "from": start, "to": end}


def _permit(raw) -> dict:
    if not isinstance(raw, dict):
        _refuse("compliance.err_permit_reference", "permit.reference")
    reference = raw.get("reference")
    if not isinstance(reference, str) or not reference.strip() or len(reference) > REFERENCE_MAX:
        _refuse("compliance.err_permit_reference", "permit.reference")
    scope = raw.get("scope") or ""
    if not isinstance(scope, str) or len(scope) > SCOPE_MAX:
        _refuse("compliance.err_permit_scope", "permit.scope")
    start, end = _dates(raw, "permit.")
    return {"reference": reference.strip(), "scope": scope, "from": start, "to": end}


async def _branch(session: AsyncSession, company_id, raw, branch_id: str) -> dict:
    if not isinstance(raw, dict):
        _refuse("compliance.err_branch_location", "location_id")
    try:
        location = uuid.UUID(str(raw.get("location_id")))
    except ValueError:
        _refuse("compliance.err_branch_location", "location_id")
    found = await session.scalar(select(Location.id).where(Location.id == location, Location.company_id == company_id))
    if found is None:
        _refuse("compliance.err_branch_location", "location_id")
    pos = raw.get("pos") or ""
    if not isinstance(pos, str) or len(pos) > POS_MAX:
        _refuse("compliance.err_branch_pos", "pos")
    return {"branch_id": branch_id, "location_id": str(location), "pos": pos, "permit": _permit(raw.get("permit"))}


def _unique(rows: list[dict]) -> None:
    seen = set()
    for b in rows:
        if (b["location_id"], b["pos"]) in seen:
            _refuse("compliance.err_branch_repeated", "location_id")
        seen.add((b["location_id"], b["pos"]))


def _store(company: Company, stored: dict) -> dict:
    company.settings = {**(company.settings or {}), KEY: stored}
    return {KEY: stored, "digest": digest(company.settings)}


def refuse_stale(company: Company, read_digest) -> None:
    if read_digest != digest(company.settings):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.err_settings_stale"))


async def write(session: AsyncSession, company: Company, raw) -> dict:
    """Store the whole key from ``raw`` (``{}`` or ``{obligation, branches}``), each value
    checked; the caller holds the company lock and has checked the digest."""
    if not isinstance(raw, dict) or set(raw) - {"obligation", "branches"}:
        _refuse("compliance.err_obligation", "tax_compliance")
    if not raw:
        await _refuse_removal(session, company, {})
        return _store(company, {})
    rows = raw.get("branches") or []
    if not isinstance(rows, list):
        _refuse("compliance.err_branch_location", "branches")
    known = {b["branch_id"] for b in branches(company.settings)}
    checked = []
    for b in rows:
        branch_id = b.get("branch_id") if isinstance(b, dict) else None
        checked.append(await _branch(session, company.id, b, branch_id if branch_id in known else str(uuid.uuid4())))
    _unique(checked)
    stored = {"obligation": _obligation(raw.get("obligation"), company.settings or {}), "branches": checked}
    await _refuse_removal(session, company, stored)
    return _store(company, stored)


async def _refuse_removal(session: AsyncSession, company: Company, stored: dict) -> None:
    """A branch a document was issued under, and an obligation once an operation was sent
    under it, are part of the legal record: they are ended on a date, never removed (409)."""
    from celerp.compliance import operations
    from celerp.models.projections import Projection

    removed = {b["branch_id"] for b in branches(company.settings)} - {b["branch_id"] for b in stored.get("branches") or []}
    if removed and await session.scalar(select(Projection.entity_id).where(
            Projection.company_id == company.id,
            Projection.state[("legal_facts", "branch", "branch_id")].as_string().in_(removed)).limit(1)):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.err_branch_in_use"))
    if named(company.settings) is not None and stored.get("obligation") is None \
            and await operations.any_opened(session, company.id):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.err_obligation_in_use"))


async def add_branch(session: AsyncSession, company: Company, raw) -> dict:
    row = await _branch(session, company.id, raw, str(uuid.uuid4()))
    rows = [*branches(company.settings), row]
    _unique(rows)
    _store(company, {"obligation": named(company.settings), "branches": rows})
    return row


async def change_branch(session: AsyncSession, company: Company, branch_id: str, raw) -> dict:
    """Change one branch's point of sale or the permit fields ``raw`` names, keeping every field
    it does not name; 404 for a branch the company does not have."""
    rows = branches(company.settings)
    at = next((n for n, b in enumerate(rows) if b["branch_id"] == branch_id), None)
    if at is None:
        raise HTTPException(status_code=404, detail=catalog_refusal("compliance.err_branch_not_found"))
    if not isinstance(raw, dict):
        _refuse("compliance.err_permit_reference", "permit.reference")
    permit = raw.get("permit", {})
    if isinstance(permit, dict):
        permit = {**rows[at]["permit"], **permit}
    rows[at] = await _branch(session, company.id, {**rows[at], **raw, "permit": permit}, branch_id)
    _unique(rows)
    _store(company, {"obligation": named(company.settings), "branches": rows})
    return rows[at]
