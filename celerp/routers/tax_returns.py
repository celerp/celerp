# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Tax returns (``celerp.compliance.returns``): list, read, prepare, classify or exclude lines,
export, file and amend a return the company's compliance module defines, and record a filing or
amendment of a restored company's past period made with the tax authority elsewhere."""
from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, BeforeValidator, Field
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.agent_markers import agent_excluded
from celerp.compliance import RETURN_ROUTE as _RETURN, RETURNS_PATH, returns
from celerp.compliance.answers import SUBMITTED
from celerp.db import get_session
from celerp.downloads import content_disposition
from celerp.models.company import Company
from celerp.schemas.numbers import ExactAmount
from celerp.services.auth import get_current_company_id, get_current_role, get_current_user
from celerp.services.business_time import business_today
from celerp.services.company_lock import locked_company
from celerp.services.permissions import require_permission
from ui.components.encode import inert_media_type
from ui.i18n import t

router = APIRouter(prefix="/tax-returns", tags=["tax returns"], dependencies=[Depends(get_current_user)])
_READ = {"x-celerp-agent": True}
# The return's signed-in page: where a change is checked and where the export downloads.
_SCREEN = RETURNS_PATH + _RETURN
_CHANGE = {"x-celerp-agent": True, "x-celerp-agent-check": _SCREEN}
# A filing or amendment: the person's confirmation of a recovered period's records is theirs
# alone to give, so the assistant never sends it (``x-celerp-agent-person``).
_SUBMIT = {"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key",
           "x-celerp-agent-person": ["reconciled"]}


class Digest(BaseModel):
    digest: str = Field(min_length=1, max_length=128, json_schema_extra={"x-celerp-unshown": True})


class Keyed(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=128)


class Submission(Digest, Keyed):
    """A filing or an amendment: ``idempotency_key`` names the one submission, so the same
    request sent again answers the submission already made. ``reconciled`` is the person's
    confirmation that the tax authority's records match the ones a recovered period shows: the
    fingerprint the return gave (``recovery``)."""
    reconciled: str | None = Field(default=None, min_length=1, max_length=64)


class Amend(Submission):
    reason: str | None = Field(default=None, max_length=2000)


class BoxFigures(BaseModel):
    box: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=500)
    base: ExactAmount
    tax: ExactAmount


def _identifier(value):
    """A stated identifier in its canonical form (returns.canonical_reference); anything that is
    not text is left for the field's own validation to refuse."""
    return returns.canonical_reference(value) if isinstance(value, str) else value


def _optional_identifier(value):
    """As ``_identifier``, with one that is empty in that form left out (None)."""
    value = _identifier(value)
    return None if value == "" else value


class External(Keyed):
    """A filing or amendment made with the tax authority outside this company, as the person
    states it: when, the authority's reference and answer (with the acknowledgement that tells
    apart submissions sharing a reference), the submission it amends (the accepted one the
    return names, ``recovery.accepted``), and either the figures submitted or the confirmation
    that they were the figures shown (``figures_confirmed`` with their ``digest``). The reference and
    acknowledgement enter in their canonical form (returns.canonical_reference). ``reconciled``
    is the fingerprint of the recovered period the person reviewed (``recovery``). ``target``
    names the submission the information is about when the person says which (its id, or
    ``new`` for another submission; returns._identify)."""
    kind: Literal[returns.SUBMISSION_KINDS]
    submitted_on: date
    reference: Annotated[str, BeforeValidator(_identifier)] = Field(min_length=1, max_length=200)
    acknowledgement: Annotated[str | None, BeforeValidator(_optional_identifier)] = Field(
        default=None, min_length=1, max_length=200)
    outcome: Literal[SUBMITTED]
    amends: str | None = Field(default=None, min_length=1, max_length=200)
    target: str | None = Field(default=None, min_length=1, max_length=200)
    boxes: list[BoxFigures] | None = Field(default=None, max_length=500)
    figures_confirmed: bool = False
    digest: str | None = Field(default=None, min_length=1, max_length=128)
    reconciled: str = Field(min_length=1, max_length=64)


# The stated fields are the ones the return page forwards (returns.RECORD_FIELDS); a field added
# to one and not the other stops the app at start rather than being dropped on the way.
if set(External.model_fields) - set(Keyed.model_fields) - {"boxes", "figures_confirmed", "digest"} != set(
        returns.RECORD_FIELDS):
    raise RuntimeError("External's stated fields differ from returns.RECORD_FIELDS")


class LineRef(Digest):
    doc_id: str = Field(min_length=1, max_length=200)
    line_index: int = Field(ge=0, le=100000)


class Classify(LineRef):
    code_id: str | None = Field(default=None, max_length=200)


class Exclude(LineRef):
    reason: str | None = Field(default=None, max_length=2000)


async def _company(session: AsyncSession, company_id, *, lock: bool = False):
    company = await (locked_company(session, company_id) if lock else session.get(Company, company_id))
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company


@router.get("", openapi_extra=_READ, summary="List the tax return types the company's compliance module gives and the returns prepared or filed, newest period first.")
async def list_returns(type: str | None = None, status: str | None = None, period: str | None = None,
                       company_id=Depends(get_current_company_id),
                       _: None = require_permission("view_financial_reports"),
                       session: AsyncSession = Depends(get_session)) -> dict:
    return await returns.listing(session, await _company(session, company_id), type, status, period)


@router.get("/{rtype}/periods", openapi_extra=_READ, summary="List the periods of a tax return type, newest first, as the compliance module's calendar gives them.")
async def list_periods(rtype: str, company_id=Depends(get_current_company_id),
                       _: None = require_permission("view_financial_reports"),
                       session: AsyncSession = Depends(get_session)) -> dict:
    settings = dict((await _company(session, company_id)).settings or {})
    return {"periods": returns.periods(settings, rtype, business_today(settings.get("timezone")))}


@router.get(_RETURN, openapi_extra=_READ, summary="Show a tax return's boxes, unclassified and excluded lines, missing certificates and reconciliation, or one box's lines.")
async def get_return(rtype: str, period: str, box: str | None = None, company_id=Depends(get_current_company_id),
                     _: None = require_permission("view_financial_reports"),
                     session: AsyncSession = Depends(get_session)) -> dict:
    return await returns.read(session, await _company(session, company_id), rtype, period, box)


@router.post(_RETURN + "/prepare", openapi_extra=_CHANGE, summary="Prepare a tax return: sum the period's issued documents into its boxes and record the figures.")
async def prepare(rtype: str, period: str, company_id=Depends(get_current_company_id), user=Depends(get_current_user),
                  _: None = require_permission("manage_accounting"),
                  session: AsyncSession = Depends(get_session)) -> dict:
    return await returns.prepare(session, await _company(session, company_id, lock=True), user.id, rtype, period)


@router.get(_RETURN + "/export", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": _SCREEN + "/export"}, summary="Download a tax return in the file format the compliance module writes for the authority.")
async def export(rtype: str, period: str, company_id=Depends(get_current_company_id),
                 _: None = require_permission("view_financial_reports"),
                 session: AsyncSession = Depends(get_session)) -> Response:
    content, media_type = await returns.export(session, await _company(session, company_id), rtype, period)
    suffix = {"application/json": "json", "application/xml": "xml", "text/csv": "csv",
              "application/pdf": "pdf"}.get(media_type.split(";")[0], "bin")
    return Response(content=content, media_type=inert_media_type(media_type),
                    headers={"Content-Disposition": content_disposition("attachment", f"{rtype}-{period}.{suffix}")})


@router.post(_RETURN + "/file", openapi_extra=_SUBMIT, summary="File a prepared tax return: record its figures as submitted and lock the books through the period end; a filed return is corrected by an amendment, never undone.")
async def file(rtype: str, period: str, payload: Submission, company_id=Depends(get_current_company_id),
               user=Depends(get_current_user), _: None = require_permission("manage_accounting"),
               session: AsyncSession = Depends(get_session)) -> dict:
    return await returns.file(session, await _company(session, company_id, lock=True), user.id, rtype, period,
                              payload.digest, payload.idempotency_key, payload.reconciled)


@router.post(_RETURN + "/amend", openapi_extra=_SUBMIT, summary="Amend a filed tax return with its current figures and a reason; the filed figures stay on record.")
async def amend(rtype: str, period: str, payload: Amend, company_id=Depends(get_current_company_id),
                user=Depends(get_current_user), _: None = require_permission("manage_accounting"),
                session: AsyncSession = Depends(get_session)) -> dict:
    return await returns.amend(session, await _company(session, company_id, lock=True), user.id, rtype, period,
                               payload.reason, payload.digest, payload.idempotency_key, payload.reconciled)


@router.post(_RETURN + "/record", openapi_extra=agent_excluded("authority_statement"), summary="Record a filing or amendment of a restored company's past period that was made with the tax authority elsewhere; nothing is sent.")
async def record(rtype: str, period: str, payload: External, company_id=Depends(get_current_company_id),
                 user=Depends(get_current_user), role: str = Depends(get_current_role),
                 _: None = require_permission("manage_accounting"),
                 session: AsyncSession = Depends(get_session)) -> dict:
    entry = payload.model_dump(mode="json", exclude_none=True, exclude=set(Keyed.model_fields))
    return await returns.record(session, await _company(session, company_id, lock=True), user.id, rtype, period,
                                payload.idempotency_key, entry, role)


async def _mark(session, company_id, user, rtype, period, action, payload: LineRef, **extra) -> dict:
    return await returns.mark(session, await _company(session, company_id, lock=True), user.id, rtype, period,
                              action, payload.doc_id, payload.line_index, payload.digest, **extra)


@router.post(_RETURN + "/lines/classify", openapi_extra=_CHANGE, summary="Classify an unclassified line of a tax return with a tax code; the document itself is not changed.")
async def classify(rtype: str, period: str, payload: Classify, company_id=Depends(get_current_company_id),
                   user=Depends(get_current_user), _: None = require_permission("manage_accounting"),
                   session: AsyncSession = Depends(get_session)) -> dict:
    return await _mark(session, company_id, user, rtype, period, "classify", payload, code_id=payload.code_id)


@router.post(_RETURN + "/lines/exclude", openapi_extra=_CHANGE, summary="Leave an unclassified line out of a tax return, with the reason; the document itself is not changed.")
async def exclude(rtype: str, period: str, payload: Exclude, company_id=Depends(get_current_company_id),
                  user=Depends(get_current_user), _: None = require_permission("manage_accounting"),
                  session: AsyncSession = Depends(get_session)) -> dict:
    return await _mark(session, company_id, user, rtype, period, "exclude", payload, reason=payload.reason)


@router.post(_RETURN + "/lines/unmark", openapi_extra=_CHANGE, summary="Undo the classification or exclusion of a tax return line.")
async def unmark(rtype: str, period: str, payload: LineRef, company_id=Depends(get_current_company_id),
                 user=Depends(get_current_user), _: None = require_permission("manage_accounting"),
                 session: AsyncSession = Depends(get_session)) -> dict:
    return await _mark(session, company_id, user, rtype, period, "unmark", payload)
