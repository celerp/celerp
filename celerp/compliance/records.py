# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The approval trail of the compliance module version each taxpayer runs: the
``compliance_records`` rows. ``approval`` pins the running install (``baseline``), ``evidence``
is written by the fiscal check (``celerp.compliance.gate``), and ``classification``,
``submission`` and ``authorization`` carry a newer version to activation. Rows are only ever
added; the newest row of a kind supersedes the older ones."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.compliance import entries, obligation
from celerp.localization.taxcodes import list_fingerprint
from celerp.models.company import Company
from celerp.models.compliance import ComplianceRecordRow

KINDS = ("evidence", "approval", "classification", "submission", "authorization")
# The kinds a person records; ``evidence`` is the fiscal check's own.
USER_KINDS = KINDS[1:]
CLASSIFICATIONS = ("non_material", "reapproved")
SUBMISSION_STATES = ("required", "filed", "approved", "not_required")
# A submission in one of these states no longer holds a version back.
RESOLVED = ("approved", "not_required")
REFERENCE_MAX = 100
# The modules an approval names, as last read (``refresh_pins``): a newer version of one of
# them is stored as a candidate instead of activating (``celerp.modules.importer``), which
# installs outside any database session.
_PINNED: set[str] = set()


def as_json(row: ComplianceRecordRow) -> dict:
    return {"id": str(row.id), "kind": row.kind, "module": row.module, "module_version": row.module_version,
            "body": json.loads(row.body), "reference": row.reference, "actor": row.actor,
            "created_at": row.created_at.isoformat()}


async def append(session: AsyncSession, company_id, *, kind: str, module: str, module_version: str,
                 body: dict, reference: str | None = None, actor: str | None = None) -> ComplianceRecordRow:
    row = ComplianceRecordRow(company_id=company_id, kind=kind, module=module, module_version=module_version,
                              body=json.dumps(body, sort_keys=True, default=str, ensure_ascii=False),
                              reference=reference,
                              actor=actor, created_at=datetime.now(timezone.utc))
    session.add(row)
    await session.flush()
    if kind == "approval":
        await refresh_pins(session)
    return row


async def rows(session: AsyncSession, company_id, module: str | None = None) -> list[ComplianceRecordRow]:
    """The company's records, newest first; only ``module``'s when given."""
    q = select(ComplianceRecordRow).where(ComplianceRecordRow.company_id == company_id)
    if module is not None:
        q = q.where(ComplianceRecordRow.module == module)
    order = (ComplianceRecordRow.created_at.desc(), ComplianceRecordRow.id.desc())
    return list((await session.execute(q.order_by(*order))).scalars())


async def approved(session: AsyncSession, company_id) -> dict | None:
    """The company's newest ``approval`` record, or None."""
    row = next((r for r in await rows(session, company_id) if r.kind == "approval"), None)
    return as_json(row) if row else None


async def approvals(session: AsyncSession, module: str | None = None) -> dict:
    """``{company_id: newest approval row}`` of every company with one, only those naming
    ``module`` when given: the approved taxpayers."""
    q = select(ComplianceRecordRow).where(ComplianceRecordRow.kind == "approval")
    newest: dict = {}
    for row in (await session.execute(q.order_by(ComplianceRecordRow.created_at))).scalars():
        newest[row.company_id] = row
    return {c: r for c, r in newest.items() if module is None or r.module == module}


async def refresh_pins(session: AsyncSession) -> None:
    """Read again the modules every company's newest approval names; done at start, before
    each install and at each approval."""
    _PINNED.clear()
    _PINNED.update(r.module for r in (await approvals(session)).values())


def pinned(module: str) -> bool:
    """Whether a company's approval names ``module``, as last read."""
    return module in _PINNED


def package_path(module: str) -> Path | None:
    """The folder of the importable package ``module``, or None."""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return None
    locations = list(spec.submodule_search_locations or []) if spec else []
    return Path(locations[0]) if locations else None


def running_digest(module: str) -> str:
    """The content digest of ``module``'s files as they are now, empty when it is not installed.
    Read at every check, so files changed in place no longer match the package approved."""
    from celerp.modules.loader import module_content_digest

    path = package_path(module)
    return (module_content_digest(path) if path else None) or ""


def fixture_digests(fixtures: list[dict]) -> dict:
    return {f["name"]: f["expected_digest"] for f in fixtures}


async def baseline(session: AsyncSession, company_id) -> dict:
    """The running install as the company's approved baseline: the app build, its compliance
    module with version and content digest, a digest of the configuration that shapes its
    output (obligation with branches, tax rules, tax identities), of the country pack it
    depends on, and the fiscal fixture digests the module answers now. A module whose fixtures
    cannot be read gives none."""
    from celerp.services.update import installed_version

    settings = (await session.get(Company, company_id)).settings or {}
    module = (obligation.named(settings) or {}).get("module") or ""
    fixtures = fiscal_fixtures(settings) if module else None
    return {
        "app_build": installed_version(),
        "module": module,
        "module_version": entries.module_version(module) if module else "",
        "module_digest": running_digest(module) if module else "",
        "config_digest": list_fingerprint({obligation.KEY: obligation.value(settings),
                                           "taxes": settings.get("taxes") or [],
                                           "tax_ids": settings.get("tax_ids") or {}}),
        "dependency_digests": {"localization": list_fingerprint(settings.get("localization") or {})},
        "baseline_digests": fixture_digests(fixtures) if isinstance(fixtures, list) else {},
    }


def fiscal_fixtures(settings: dict):
    """The fixtures the company's compliance module answers for its obligation's country: a
    list, None when the module fills none, ``entries.NOT_CHECKED`` when they failed."""
    country = (obligation.named(settings) or {}).get("country")
    return entries.ask("fiscal_fixtures", country, settings, None) if country else None


def submission_kinds(settings: dict):
    """The submissions the company's module lists for its country: a list, None when it
    fills none, ``entries.NOT_CHECKED`` when the module failed."""
    country = (obligation.named(settings) or {}).get("country")
    return entries.ask("submission_kinds", country, settings, None) if country else None


def _of(found: list[ComplianceRecordRow], kind: str, version: str) -> list[ComplianceRecordRow]:
    return [r for r in found if r.kind == kind and r.module_version == version]


def of_package(found: list[ComplianceRecordRow], version: str, digest: str) -> list[ComplianceRecordRow]:
    """``found`` without the records of ``version`` that name other package contents than
    ``digest``: a package stored again under the version of another starts with none of that
    one's evidence, classification, submissions or authorization."""
    return [r for r in found if r.kind == "approval" or r.module_version != version
            or json.loads(r.body).get("module_digest") == digest]


def open_submissions(found: list[ComplianceRecordRow], version: str) -> list[str]:
    """The submission keys of ``version`` whose newest state is not yet resolved."""
    states: dict[str, str] = {}
    for row in reversed(_of(found, "submission", version)):
        body = json.loads(row.body)
        states[body["key"]] = body["state"]
    return sorted(k for k, s in states.items() if s not in RESOLVED)


def classification(found: list[ComplianceRecordRow], version: str) -> str | None:
    rows_ = _of(found, "classification", version)
    return json.loads(rows_[0].body)["classification"] if rows_ else None


def has_evidence(found: list[ComplianceRecordRow], version: str) -> bool:
    return bool(_of(found, "evidence", version))


def cleared(found: list[ComplianceRecordRow], version: str) -> bool:
    """Whether ``version`` is classified with every submission resolved."""
    return classification(found, version) is not None and not open_submissions(found, version)


def has_authorization(found: list[ComplianceRecordRow], version: str) -> bool:
    return bool(_of(found, "authorization", version))


def authorized(found: list[ComplianceRecordRow], version: str) -> bool:
    """Whether ``version`` may run for this taxpayer: cleared and express authorization recorded."""
    return cleared(found, version) and has_authorization(found, version)


def _refuse(key: str, /, field: str, **params) -> None:
    from celerp.accounting_roles import catalog_refusal

    raise HTTPException(status_code=422, detail=catalog_refusal(key, field=field, **params))


def _conflict(key: str, /, **params) -> None:
    from celerp.accounting_roles import catalog_refusal

    raise HTTPException(status_code=409, detail=catalog_refusal(key, **params))


async def waiting(session: AsyncSession, module: str, version: str, digest: str) -> list[str]:
    """The names of the taxpayers whose approval names ``module`` and who have not yet
    authorized the package of ``version`` with the content ``digest``, in name order."""
    names = []
    for company_id in await approvals(session, module):
        if not authorized(of_package(await rows(session, company_id, module), version, digest), version):
            names.append((await session.get(Company, company_id)).name)
    return sorted(names)


async def ready(session: AsyncSession, module: str, version: str, digest: str) -> bool:
    """Whether every taxpayer whose approval names ``module`` has authorized that package."""
    return bool(await approvals(session, module)) and not await waiting(session, module, version, digest)


async def state(session: AsyncSession, company: Company) -> dict:
    """What the approval page offers the company: its compliance module, the approved and the
    waiting version, the content digest of the package waiting (a record of that version
    names it), and the submissions the module lists (None when it fills none), or
    ``submissions_unreadable`` when the module failed to list them."""
    from celerp.modules import importer

    settings = company.settings or {}
    module = (obligation.named(settings) or {}).get("module") or None
    kinds = submission_kinds(settings) if module else None
    candidate = importer.candidates().get(module) if module else None
    return {"module": module,
            "approved": ((await approved(session, company.id)) or {}).get("module_version"),
            "candidate": candidate,
            "candidate_digest": importer.candidate_digest(module) if candidate else None,
            "submission_kinds": None if kinds is entries.NOT_CHECKED else kinds,
            "submissions_unreadable": kinds is entries.NOT_CHECKED}


async def submit(session: AsyncSession, company: Company, raw: dict, actor: str | None) -> dict:
    """Record what a person sends for the company's compliance module (V7): ``approval``
    pins the running install; ``classification``, ``submission`` and ``authorization`` name
    the approved version or the candidate waiting, and its package by ``module_digest``: the
    approval's for the approved version, the content digest the approval page read for the
    candidate, refused when another package waits now. Only records naming the same package
    count for it. The caller commits, then calls ``activate``."""
    from celerp.compliance import gate
    from celerp.modules import importer

    kind = raw.get("kind")
    if kind not in USER_KINDS:
        _refuse("compliance.err_record_kind", "kind")
    settings = company.settings or {}
    module = (obligation.named(settings) or {}).get("module")
    if not module:
        _conflict("compliance.err_record_no_obligation")
    reference = str(raw.get("reference") or "").strip() or None
    if reference and len(reference) > REFERENCE_MAX:
        _refuse("compliance.err_record_reference", "reference")
    body = raw.get("body")
    if kind == "approval":
        if not reference:
            _refuse("compliance.err_record_reference", "reference")
        if body is not None:
            _refuse("compliance.err_record_body", "body")
        if gate.STARTUP:
            _conflict("compliance.startup_check_failed")
        body = await baseline(session, company.id)
        version = body["module_version"]
    else:
        body = body if isinstance(body, dict) else {}
        version = str(raw.get("module_version") or "")
        approved_row = await approved(session, company.id)
        candidate = importer.candidates().get(module)
        found = await rows(session, company.id, module)
        if version and version not in {(approved_row or {}).get("module_version"), candidate} and any(
                r.kind == "approval" and r.module_version == version for r in found):
            _conflict("compliance.err_record_superseded", version=version)
        if not version or version not in {(approved_row or {}).get("module_version"), candidate}:
            _refuse("compliance.err_record_version", "module_version", version=version or "--")
        if version == candidate:
            package = raw.get("module_digest")
            if not package or (version, package) != await gate.candidate_evidence(session, module, company.id):
                _refuse("compliance.err_record_package", "module_digest", version=version)
            found = await rows(session, company.id, module)  # with the evidence just recorded
        else:
            package = approved_row["body"].get("module_digest") or ""
        found = of_package(found, version, package)
        body = {**await _checked(kind, body, reference, version, found, settings, module), "module_digest": package}
    row = await append(session, company.id, kind=kind, module=module, module_version=version, body=body,
                       reference=reference, actor=actor)
    return as_json(row)


async def activate(session: AsyncSession, record: dict) -> bool:
    """After ``record`` is committed: swap in the package it names once every taxpayer whose
    approval names the module has authorized that package. Read after the commit, so of two
    taxpayers authorizing at once the one committed last sees both. Returns whether it was
    swapped in; a swap that fails raises and is tried again by the next record of the package."""
    from celerp.modules import importer

    module, version, digest = record["module"], record["module_version"], record["body"].get("module_digest")
    if record["kind"] == "approval" or not digest or not await ready(session, module, version, digest):
        return False
    return await asyncio.to_thread(importer.activate_candidate, module, version, digest)


async def _checked(kind: str, body: dict, reference: str | None, version: str,
                   found: list[ComplianceRecordRow], settings: dict, module: str) -> dict:
    """The body of a ``classification``, ``submission`` or ``authorization`` record, refused
    naming the key that is wrong."""
    if kind == "authorization":
        approved_version = next((r.module_version for r in found if r.kind == "approval"), None)
        if version != approved_version and classification(found, version) is None:
            _refuse("compliance.err_record_unclassified", "classification", version=version)
        return {}
    kinds = submission_kinds(settings)
    if kinds is entries.NOT_CHECKED:
        _conflict("compliance.err_submissions_unreadable", module=module)
    if kind == "classification":
        value = body.get("classification")
        if value not in CLASSIFICATIONS:
            _refuse("compliance.err_record_classification", "classification")
        if value == "reapproved" and not reference:
            _refuse("compliance.err_record_reference", "reference")
        if value == "non_material" and not has_evidence(found, version):
            _refuse("compliance.err_record_no_evidence", "module_version", version=version)
        return {"classification": value}
    if body.get("key") not in {k["key"] for k in kinds or []}:
        _refuse("compliance.err_record_key", "key")
    if body.get("state") not in SUBMISSION_STATES:
        _refuse("compliance.err_record_state", "state")
    return {"key": body["key"], "state": body["state"]}
