# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tax compliance: the company's obligation with its branches and permits
(``celerp.compliance.obligation``), the credentials its compliance module uses with the tax
authority, stored encrypted and shown by label and fingerprint only
(``celerp.compliance.credentials``), and the approval trail of the module version it runs
(``celerp.compliance.records``), and the statutory operations sent to the tax authority with
an outcome an admin records when the authority's answer never came
(``celerp.compliance.operations``)."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import catalog_refusal
from celerp.agent_markers import agent_excluded
from celerp.compliance.answers import SUBMITTED
from celerp.compliance import CREDENTIALS_PATH, SETTINGS_PATH, checklist, credentials, obligation, operations, records, returns, scheduler
from celerp.db import get_session
from celerp.models.company import Company
from celerp.modules import slots
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.company_lock import locked_company
from celerp.services.permissions import require_permission
from ui.i18n import t

router = APIRouter(prefix="/compliance", tags=["tax compliance"], dependencies=[Depends(get_current_user)])
_READ = {"x-celerp-agent": True}
_CHANGE = {"x-celerp-agent": True, "x-celerp-agent-check": CREDENTIALS_PATH}
_HANDLE = "/credentials/{handle}"
_SETTINGS = {"x-celerp-agent": True, "x-celerp-agent-check": SETTINGS_PATH}
# An approval or authorization is the taxpayer's own statement to the tax authority, so it is
# recorded by a person on the Approval page, never by the assistant.
_RECORD = agent_excluded("authority_statement")
OUTCOME_REFERENCE_MAX = 100
# A credential typed into the chat would sit in its history, so storing one stays off the assistant.
_SECRET = agent_excluded("secret")


def _invalid(detail: dict):
    """Refuse the body with ``detail``, a refusal naming the field in ``params.field``."""
    raise HTTPException(status_code=422, detail=detail)


async def _locked(session: AsyncSession, company_id) -> Company:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company


async def _secret(file: UploadFile | None, secret: str | None) -> bytes:
    """The credential from the uploaded file, else the pasted text: present and at most 64 KB."""
    value = await file.read(credentials.SECRET_MAX_BYTES + 1) if file is not None and file.filename \
        else (secret or "").encode()
    if not value:
        _invalid(catalog_refusal("compliance.err_secret_empty", field="secret"))
    if len(value) > credentials.SECRET_MAX_BYTES:
        _invalid(catalog_refusal("compliance.err_secret_too_large", field="secret"))
    return value


def _label(label: str | None, *, required: bool = True) -> str | None:
    label = (label or "").strip()
    if not label and not required:
        return None
    if not label or len(label) > credentials.LABEL_MAX:
        _invalid(catalog_refusal("compliance.err_credential_label", field="label"))
    return label


def _module(module: str) -> str:
    """A running module that sends to a tax authority or signs records."""
    if not any(e.get("_module") == module and e.get("kind") in credentials.CREDENTIAL_KINDS
               for e in slots.get(obligation.KEY)):
        _invalid(catalog_refusal("compliance.err_module_no_credential", field="module", module=module))
    return module


async def _row(session: AsyncSession, company_id, handle: str):
    row = await credentials.get(session, company_id, handle)
    if row is None:
        raise HTTPException(status_code=404, detail=catalog_refusal("compliance.err_credential_not_found"))
    return row


@router.get("/credentials", openapi_extra=_READ, summary="List the company's tax authority credentials by label and fingerprint, newest first, each saying whether it can still be used.")
async def list_credentials(company_id=Depends(get_current_company_id),
                           _: None = require_permission("manage_company_settings"),
                           session: AsyncSession = Depends(get_session)) -> list[dict]:
    return await credentials.listing(session, company_id)


@router.post("/credentials", openapi_extra=_SECRET, summary="Store a tax authority credential for a compliance module, from a file or pasted text, encrypted; answers its handle, label and fingerprint.")
async def store_credential(label: str = Form(""), module: str = Form(""), secret: str | None = Form(None),
                           file: UploadFile | None = File(None), company_id=Depends(get_current_company_id),
                           _: None = require_permission("manage_company_settings"),
                           session: AsyncSession = Depends(get_session)) -> dict:
    value, label, module = await _secret(file, secret), _label(label), _module(module)
    await _locked(session, company_id)
    stored = await credentials.store(session, company_id, module=module, label=label, secret=value)
    await session.commit()
    return stored


@router.post(_HANDLE + "/replace", openapi_extra=_SECRET, summary="Replace a stored credential's secret, and its label when given, keeping its handle so open operations use the new one.")
async def replace_credential(handle: str, label: str | None = Form(None), secret: str | None = Form(None),
                             file: UploadFile | None = File(None), company_id=Depends(get_current_company_id),
                             _: None = require_permission("manage_company_settings"),
                             session: AsyncSession = Depends(get_session)) -> dict:
    await _locked(session, company_id)
    row = await _row(session, company_id, handle)
    value, label = await _secret(file, secret), _label(label, required=False)
    replaced = await credentials.replace(session, row, secret=value, label=label)
    await session.commit()
    return replaced


@router.delete(_HANDLE, openapi_extra=_CHANGE, summary="Delete a stored credential; refused while an operation that uses it is open.")
async def delete_credential(handle: str, company_id=Depends(get_current_company_id),
                            _: None = require_permission("manage_company_settings"),
                            session: AsyncSession = Depends(get_session)) -> dict:
    await _locked(session, company_id)
    row = await _row(session, company_id, handle)
    if waiting := await operations.open_operations(session, company_id, row.module):
        raise HTTPException(status_code=409, detail=catalog_refusal("compliance.credential_in_use",
                                                                    operation=waiting[0].operation_id))
    await credentials.end(session, row)
    await session.commit()
    return {"handle": handle, "deleted": True}


@router.get("/obligation", openapi_extra=_READ, summary="Read the company's tax authority obligation, its branches and permits, the digest a change must send back, and the compliance modules an obligation can name.")
async def get_obligation(company_id=Depends(get_current_company_id),
                         _: None = require_permission("manage_module_settings"),
                         session: AsyncSession = Depends(get_session)) -> dict:
    company = await session.get(Company, company_id)
    return {obligation.KEY: obligation.value(company.settings), "digest": obligation.digest(company.settings),
            "modules": obligation.modules()}


@router.get("/checklist", openapi_extra=_READ, summary="Check what issuing under the tax authority obligation needs: the module, its credential, approval, the start-up fiscal check and branch permits, each open item with its next step; with the module's rule changes still to come and the authority number ranges running out.")
async def get_checklist(company_id=Depends(get_current_company_id),
                        _: None = require_permission("manage_module_settings"),
                        session: AsyncSession = Depends(get_session)) -> dict:
    return await checklist.checklist(session, await session.get(Company, company_id))


@router.put("/obligation", openapi_extra=_SETTINGS, summary="Write the whole tax authority obligation with its branches and permits, sending the digest last read; refused when the settings changed since.")
async def put_obligation(tax_compliance: dict = Body(...), digest: str = Body(...),
                         company_id=Depends(get_current_company_id),
                         _: None = require_permission("manage_company_settings"),
                         session: AsyncSession = Depends(get_session)) -> dict:
    company = await _locked(session, company_id)
    obligation.refuse_stale(company, digest)
    stored = await obligation.write(session, company, tax_compliance)
    await session.commit()
    return stored


@router.post("/branches", openapi_extra=_SETTINGS, summary="Add a branch or point of sale on one of the company's locations, with the permit the tax authority gave it.")
async def add_branch(body: dict = Body(...), company_id=Depends(get_current_company_id),
                     _: None = require_permission("manage_company_settings"),
                     session: AsyncSession = Depends(get_session)) -> dict:
    row = await obligation.add_branch(session, await _locked(session, company_id), body)
    await session.commit()
    return row


@router.patch("/branches/{branch_id}", openapi_extra=_SETTINGS, summary="Change a branch's point of sale or permit, such as ending the permit on a date.")
async def change_branch(branch_id: str, body: dict = Body(...), company_id=Depends(get_current_company_id),
                        _: None = require_permission("manage_company_settings"),
                        session: AsyncSession = Depends(get_session)) -> dict:
    row = await obligation.change_branch(session, await _locked(session, company_id), branch_id, body)
    await session.commit()
    return row


@router.get("/records", openapi_extra=_READ, summary="List the company's compliance module approval trail, newest first: approved baselines, fiscal check evidence, classifications, submissions and authorizations.")
async def list_records(company_id=Depends(get_current_company_id),
                       _: None = require_permission("manage_company_settings"),
                       session: AsyncSession = Depends(get_session)) -> list[dict]:
    return [records.as_json(r) for r in await records.rows(session, company_id)]


@router.get("/approval", openapi_extra=_READ, summary="Read what the approval trail can record now: the company's compliance module, its approved version, the newer version waiting for approval, and the submissions the module lists.")
async def approval_state(company_id=Depends(get_current_company_id),
                         _: None = require_permission("manage_company_settings"),
                         session: AsyncSession = Depends(get_session)) -> dict:
    return await records.state(session, await session.get(Company, company_id))


@router.post("/records", openapi_extra=_RECORD, summary="Record an approved baseline of the running compliance module, or a classification, submission or authorization of a module version; the record completing every taxpayer's authorization activates the version waiting.")
async def add_record(body: dict = Body(...), company_id=Depends(get_current_company_id),
                     user=Depends(get_current_user), _: None = require_permission("manage_company_settings"),
                     session: AsyncSession = Depends(get_session)) -> dict:
    from celerp.accounting_roles import refusal_detail
    from celerp.modules.importer import ModuleImportError

    stored = await records.submit(session, await _locked(session, company_id), body, str(user.id))
    await session.commit()
    try:
        await records.activate(session, stored)
    except ModuleImportError as exc:
        # The record is kept; recording it again tries the swap again.
        raise HTTPException(status_code=503, detail=refusal_detail(exc))
    return stored


def _day(value: str | None, field: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        _invalid(catalog_refusal("compliance.err_operation_date", field=field))


@router.get("/operations", openapi_extra=_READ, summary="List the company's statutory operations sent to the tax authority, newest first, each at its state; filter by state and by the day it opened.")
async def list_operations(state: str | None = None, start: str | None = Query(None, alias="from"),
                          end: str | None = Query(None, alias="to"), company_id=Depends(get_current_company_id),
                          _: None = require_permission("manage_module_settings"),
                          session: AsyncSession = Depends(get_session)) -> list[dict]:
    if state and state not in operations.STATES:
        _invalid(catalog_refusal("compliance.err_operation_state", field="state"))
    rows = await operations.listing(session, company_id, state=state, start=_day(start, "from"), end=_day(end, "to"))
    settings = (await session.get(Company, company_id)).settings
    return [{**row, "waiting": scheduler.held(row["module"], row["kind"], row["state"], settings)} for row in rows]


@router.get("/operations/chain", openapi_extra=_READ, summary="Check the company's record chain of statutory operations: every record whose link to the record before it in its series is broken.")
async def operations_chain(company_id=Depends(get_current_company_id),
                           _: None = require_permission("manage_module_settings"),
                           session: AsyncSession = Depends(get_session)) -> list[dict]:
    return await operations.chain_breaks(session, company_id)


@router.post("/operations/{operation_id}/outcome", openapi_extra=_RECORD, summary="Record the tax authority's answer, accepted or rejected with its reference, for an operation whose answer never came.")
async def record_outcome(operation_id: str, body: dict = Body(...), company_id=Depends(get_current_company_id),
                         user=Depends(get_current_user), _: None = require_permission(scheduler.OUTCOME_PERMISSION),
                         session: AsyncSession = Depends(get_session)) -> dict:
    await _locked(session, company_id)
    newest = await operations.newest(session, company_id, operation_id)
    if newest is None:
        raise HTTPException(status_code=404, detail=catalog_refusal("compliance.err_operation_not_found"))
    if refused := operations.answer_refusal(await operations.opening(session, company_id, operation_id), newest):
        raise HTTPException(status_code=409, detail=refused)
    state, reference = body.get("state"), returns.canonical_reference(str(body.get("reference") or ""))
    if state not in SUBMITTED:
        _invalid(catalog_refusal("compliance.err_outcome_state", field="state"))
    if not reference or len(reference) > OUTCOME_REFERENCE_MAX:
        _invalid(catalog_refusal("compliance.err_outcome_reference", field="reference"))
    if await scheduler.record_outcome(session, operation_id, company_id, state, authority_ids={"reference": reference},
                                      message=reference if state == "rejected" else None, actor=user.id):
        await session.rollback()
        raise HTTPException(status_code=503, detail=catalog_refusal("compliance.outcome_failed"))
    await session.commit()
    return {"operation_id": operation_id, "state": state}
