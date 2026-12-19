# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Files on an asset: photos, manuals, warranties and the like, each tagged and described.

The bill or invoice an asset came from, or was sold on, keeps its own files; they are
listed with the asset's only to roles that see money (view_financial_reports), since a
bill shows what was paid. The asset's own bills, valuations, insurance and disposal
papers (views.FINANCIAL_TAGS) are listed and served only to those roles too.
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, refusal_detail
from celerp.db import get_session
from celerp.services.attachments import (
    attach_file, form_fields, local_attachment_url_path, storing, upload_body, uploaded_form,
)
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.permissions import require_permission

from celerp_fixed_assets import setup, views
from celerp_fixed_assets.moves import _locked_assets
from celerp_fixed_assets.store import _emit, _state
from ui.components.encode import inert_media_type
from ui.i18n import t

ENTITY_TYPE = "fa_asset"
ATTACHED = "fa.asset.file_attached"
# The tags an asset's files carry; the order is the order offered.
ASSET_FILE_TAGS = ("bills", "photos", "warranties", "manuals", "insurance", "maintenance", "registrations",
                   "valuations", "disposal", "other")
# What a custodian sees of the files on the assets in their care.
CUSTODIAN_TAGS = ("photos", "manuals")
MANUAL_PREFIX = "je:manual:"

router = APIRouter(prefix="/fixed-assets/api", tags=["fixed-assets"], dependencies=[Depends(get_current_user)])
_VIEW = [require_permission("view_fixed_assets")]
_MANAGE = [require_permission("manage_fixed_assets")]


# The text part of an asset file upload, beside its file.
class AssetFileForm(BaseModel):
    document_tag: str = ""


def file_of(state: dict, file_id: str) -> dict:
    match = next((f for f in state.get("files") or [] if f.get("id") == file_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=t("fixed_assets.err_no_such_file_asset"))
    return match


def checked_tag(tag: str | None) -> str | None:
    """A tag an asset's file may carry, or None for no tag; anything else is refused by name."""
    tag = (tag or "").strip() or None
    if tag is not None and tag not in ASSET_FILE_TAGS:
        raise setup.refuse("fixed_assets.err_asset_s_file_cannot_tagged_tag", tag=tag, asset_file_tags=', '.join(ASSET_FILE_TAGS))
    return tag


def serve(company_id, match: dict):
    """The stored file itself: a redirect for a file kept in cloud storage, else the local file."""
    url = match.get("url") or ""
    if url.startswith(("http://", "https://")):
        return RedirectResponse(url)
    dest = local_attachment_url_path(str(company_id), url)
    if dest is None or not dest.exists():
        raise HTTPException(status_code=404, detail=t("fixed_assets.err_file_no_longer_stored"))
    return FileResponse(path=str(dest), filename=match["filename"],
                        media_type=inert_media_type(match.get("mime")))


async def store_file(session, company_id, user_id, asset_id: str, file: UploadFile, tag: str | None,
                     *, also=None) -> dict:
    """Store an upload and attach it to the asset in one unit. ``also(state, meta)`` runs on
    the locked asset and the stored file before the file is attached and in the same unit,
    so its refusal leaves no stored file behind and what it records lands only with the file."""
    async with storing(session, company_id) as store:
        try:
            meta = await store.upload(file)
        except Refused as exc:
            raise HTTPException(status_code=413, detail=refusal_detail(exc)) from None
        ((_, state),) = await _locked_assets(session, company_id, [asset_id])
        if also is not None:
            await also(state, meta)
        await attach_file(session, company_id, ENTITY_TYPE, asset_id, meta, user_id, source="fixed_assets",
                          document_tag=tag)
    return meta


async def store_on_assets(session, company_id, user_id, asset_ids: list[str], file: UploadFile, tag: str) -> list[dict]:
    """Store a copy of one upload on each asset, all in one unit: every asset gets its copy
    or none does. Each copy is the asset's own file, removed from it alone."""
    stored = []
    async with storing(session, company_id) as store:
        await _locked_assets(session, company_id, asset_ids)
        for asset_id in asset_ids:
            await file.seek(0)
            try:
                meta = await store.upload(file)
            except Refused as exc:
                raise HTTPException(status_code=413, detail=refusal_detail(exc)) from None
            await attach_file(session, company_id, ENTITY_TYPE, asset_id, meta, user_id, source="fixed_assets",
                              document_tag=tag)
            stored.append({"asset_id": asset_id, "file_id": meta["id"]})
    return stored


async def _locked_file(session, company_id, asset_id: str, file_id: str) -> dict:
    ((_, state),) = await _locked_assets(session, company_id, [asset_id])
    return file_of(state, file_id)


async def _record(session, company_id, user_id, asset_id: str, event_type: str, data: dict) -> dict:
    await _emit(session, company_id, user_id, asset_id, ENTITY_TYPE, event_type,
                {"entity_id": asset_id, "entity_type": ENTITY_TYPE, **data})
    await session.commit()
    return {"id": asset_id, "files": (await _state(session, company_id, asset_id) or {}).get("files") or []}


async def linked(session, company_id, state: dict) -> list[dict]:
    """The files on the documents behind an asset: the bills its cost came from and its sale
    invoice. Each carries the document it sits on and that document's number."""
    from celerp_fixed_assets.sales import doc_number

    documents = [s["source"].rsplit(":", 1)[0] for s in state.get("sources") or [] if s.get("source")]
    if (state.get("sale") or {}).get("invoice_id"):
        documents.append(state["sale"]["invoice_id"])
    out = []
    for doc_id in dict.fromkeys(d for d in documents if not d.startswith(MANUAL_PREFIX)):
        doc = await _state(session, company_id, doc_id)
        for f in (doc or {}).get("files") or []:
            out.append({**f, "document": doc_id, "document_ref": doc_number(doc, doc_id)})
    return out


# ── Routes ───────────────────────────────────────────────────────────────────


async def _asset_state(session, company_id, asset_id: str) -> dict:
    state = await _state(session, company_id, asset_id)
    if state is None or not state.get("number"):
        raise HTTPException(status_code=404, detail=t("fixed_assets.err_no_such_asset_2"))
    return state


@router.get("/assets/{asset_id}/files", dependencies=_VIEW, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_financial_reports"]}, summary="List the files attached to a fixed asset.")
async def list_files(asset_id: str, company_id=Depends(get_current_company_id), money: bool = Depends(views.money_shown),
                     session: AsyncSession = Depends(get_session)) -> dict:
    state = await _asset_state(session, company_id, asset_id)
    return {"files": views.readable(state.get("files") or [], money),
            "linked": await linked(session, company_id, state) if money else [], "tags": list(ASSET_FILE_TAGS)}


@router.post("/assets/{asset_id}/files", dependencies=_MANAGE, openapi_extra={**upload_body(AssetFileForm), "x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/assets/new"}, summary="Attach a file to a fixed asset, such as an invoice or photo.")
async def upload_file(asset_id: str, request: Request,
                      company_id=Depends(get_current_company_id), user=Depends(get_current_user),
                      session: AsyncSession = Depends(get_session)) -> dict:
    async with uploaded_form(request, session) as form:
        tag = checked_tag(form_fields(form, AssetFileForm).document_tag)
        return await store_file(session, company_id, user.id, asset_id, form["file"], tag)


@router.post("/assets/{asset_id}/files/{file_id}/tag", dependencies=_MANAGE, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/assets/new"}, summary="Change the tag of a file attached to a fixed asset.")
async def tag_file(asset_id: str, file_id: str, document_tag: str = Form(""),
                   company_id=Depends(get_current_company_id), user=Depends(get_current_user),
                   session: AsyncSession = Depends(get_session)) -> dict:
    tag = checked_tag(document_tag)
    f = await _locked_file(session, company_id, asset_id, file_id)
    return await _record(session, company_id, user.id, asset_id, "fa.asset.file_tagged",
                         {"file_id": file_id, "document_tag": tag or "", "filename": f.get("filename")})


@router.patch("/assets/{asset_id}/files/{file_id}/description", dependencies=_MANAGE, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/assets/new"}, summary="Change the description of a file attached to a fixed asset.")
async def describe_file(asset_id: str, file_id: str, description: str = Form(""),
                        company_id=Depends(get_current_company_id), user=Depends(get_current_user),
                        session: AsyncSession = Depends(get_session)) -> dict:
    f = await _locked_file(session, company_id, asset_id, file_id)
    return await _record(session, company_id, user.id, asset_id, "fa.asset.file_described",
                         {"file_id": file_id, "description": description.strip(), "filename": f.get("filename")})


@router.get("/assets/{asset_id}/files/{file_id}", dependencies=_VIEW, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_financial_reports"], "x-celerp-agent-download": "/fixed-assets/assets/{asset_id}/files/{file_id}/download"}, summary="Download a file attached to a fixed asset.")
async def download_file(asset_id: str, file_id: str, company_id=Depends(get_current_company_id),
                        money: bool = Depends(views.money_shown), session: AsyncSession = Depends(get_session)):
    f = file_of(await _asset_state(session, company_id, asset_id), file_id)
    if not money and views.financial_file(f):
        raise HTTPException(status_code=403, detail=t("fixed_assets.err_your_role_cannot_open_files_show"))
    return serve(company_id, f)


@router.post("/classes/{class_id}/valuer-report", dependencies=_MANAGE, openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/classes/{class_id}/apply"}, summary="Attach the valuer's report behind a class revaluation to every asset in it.")
async def attach_valuer_report(class_id: str, request: Request, company_id=Depends(get_current_company_id),
                               user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """The valuer's report behind a class revaluation, kept on every asset in use in the class."""
    from celerp_fixed_assets.remeasure import class_assets

    cls = await setup.get_class(session, company_id, class_id)
    asset_ids = [a for a, _ in await class_assets(session, company_id, class_id)]
    if not asset_ids:
        raise setup.refuse("fixed_assets.err_no_assets_use_name_keep_report", name=cls['name'])
    async with uploaded_form(request, session) as form:
        file = form["file"]
        stored = await store_on_assets(session, company_id, user.id, asset_ids, file, "valuations")
        return {"filename": file.filename, "files": stored}


@router.post("/classes/{class_id}/valuer-report/remove", dependencies=_MANAGE, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/classes/{class_id}/apply"}, summary="Remove a valuer's report attached by mistake from every asset it was kept on.")
async def remove_valuer_report(class_id: str, body: dict = Body(...), company_id=Depends(get_current_company_id),
                               user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    """Take a valuer's report attached by mistake off every asset it was kept on."""
    files = body.get("files") or []
    if not isinstance(files, list) or not all(isinstance(c, dict) for c in files):
        raise setup.refuse("fixed_assets.err_name_each_report_s_files_by")
    copies = [(str(c.get("asset_id") or ""), str(c.get("file_id") or "")) for c in files]
    if not copies:
        raise setup.refuse("fixed_assets.err_name_report_s_files_remove")
    held = dict(await _locked_assets(session, company_id, sorted({a for a, _ in copies})))
    for asset_id, file_id in copies:
        state = held.get(asset_id) or {}
        if state.get("class_id") != class_id:
            raise HTTPException(status_code=404, detail=t("fixed_assets.err_no_such_file_asset"))
        f = file_of(state, file_id)
        await _emit(session, company_id, user.id, asset_id, ENTITY_TYPE, "fa.asset.file_deleted",
                    {"entity_id": asset_id, "entity_type": ENTITY_TYPE, "file_id": file_id,
                     "filename": f.get("filename")})
    await session.commit()
    return {"removed": len(copies)}


@router.delete("/assets/{asset_id}/files/{file_id}", dependencies=_MANAGE, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/fixed-assets/assets/new"}, summary="Delete a file attached to a fixed asset.")
async def delete_file(asset_id: str, file_id: str, company_id=Depends(get_current_company_id),
                      user=Depends(get_current_user), session: AsyncSession = Depends(get_session)) -> dict:
    f = await _locked_file(session, company_id, asset_id, file_id)
    return await _record(session, company_id, user.id, asset_id, "fa.asset.file_deleted",
                         {"file_id": file_id, "filename": f.get("filename")})
