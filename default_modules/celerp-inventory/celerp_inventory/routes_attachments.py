# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""Attachment endpoints.

POST   /items/{entity_id}/attachments                     — upload one file
DELETE /items/{entity_id}/attachments/{id}                — remove one attachment
PUT    /items/{entity_id}/attachments/{id}/preview        — set preview image (images only)
POST   /items/attachments/bulk                            — ZIP upload; SKU-matched bulk attach
GET    /items/attachments/bulk/template                   — download a sample ZIP README

attachment_type values: image | video | certificate | view_360
preview_image_id: item-level field, only valid for type=image attachments.

On upload:
  - attachment_type query param overrides MIME inference (required for view_360).
  - preview_image_id auto-set to first image if none exists yet.
On delete:
  - If deleted attachment was the preview, fallback to first remaining image (or None).
"""

from __future__ import annotations

import io
import logging
import uuid
import zipfile
from pathlib import Path as _Path
from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, refusal_detail
from celerp.db import get_session
from celerp.events.engine import emit_event
from celerp.importers.tabular import ZIP_ERRORS, check_zip_member, read_zip_member, zip_directory_fits
from celerp.models.projections import Projection
from celerp.services.attachments import (
    MAX_BULK_ARCHIVE_BYTES,
    AttachmentType,
    attach_file,
    check_file_size,
    get_or_create_thumbnail,
    item_file_role,
    local_attachment_url_path,
    merge_attachments,
    remove_attachment,
    resolve_preview_image_id,
    storing,
    upload_body,
    uploaded_form,
)
from celerp.services.backup_import import _STAGED_FILES
from celerp.services.auth import get_current_company_id, get_current_role, get_current_user
from celerp.services.company_lock import lock_projections
from celerp.services.cost_visibility import restricted_field_keys
from celerp.services.field_schema import get_effective_field_schema
from celerp.services.permissions import require_permission
from celerp_inventory.routes import flatten_item, get_item_projection
from ui.i18n import t
from ui.components.encode import inert_media_type
from celerp.agent_markers import agent_excluded

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])

_VALID_TYPES: set[str] = {"image", "video", "certificate", "view_360"}

# A bulk ZIP is checked against this and MAX_BULK_ARCHIVE_BYTES before anything is
# extracted: every entry's size is read from the archive directory, and extraction
# never produces more than an entry declares.
_BULK_MAX_ENTRIES = 5000


async def _patch_item_attachments(
    session: AsyncSession,
    company_id: str,
    entity_id: str,
    actor_id: str,
    new_attachments: list[dict],
    preview_image_id: str | None,
) -> None:
    """Emit item.updated with updated attachments + preview_image_id."""
    fields: dict = {
        "attachments": {"new": new_attachments},
        "preview_image_id": {"new": preview_image_id},
    }
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.updated",
        data={"fields_changed": fields},
        actor_id=actor_id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )


async def _locked_item(session: AsyncSession, company_id, entity_id: str) -> Projection:
    """The item row, locked and fresh, for a write that replaces its whole attachment list.

    Two such writes at once would each start from the same list and the later one would
    drop the earlier one's change, so each waits for the last to commit before reading."""
    row = (await lock_projections(session, company_id, [entity_id])).get(entity_id)
    if row is None or row.entity_type != "item":
        raise HTTPException(status_code=404, detail=t("inventory.err_item_not_found_2"))
    return row


@router.post("/{entity_id}/attachments", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Attach a file to an inventory item.")
async def upload_attachment(
    entity_id: str,
    request: Request,
    attachment_type: str | None = Query(default=None),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Upload one file and attach it to an item.

    Pass ?attachment_type=view_360 to tag a 360 image/video explicitly.
    """
    if attachment_type is not None and attachment_type not in _VALID_TYPES:
        raise HTTPException(status_code=422, detail=t("inventory.err_invalid_attachment_type_attachment_type", attachment_type=f'{attachment_type!r}'))

    await get_item_projection(session, company_id, entity_id)

    async with uploaded_form(request, session) as form, storing(session, company_id) as store:
        try:
            att = await store.upload(form["file"], attachment_type=attachment_type)  # type: ignore[arg-type]
        except Refused as exc:
            raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc

        row = await _locked_item(session, company_id, entity_id)
        existing: list[dict] = row.state.get("attachments") or []
        updated = merge_attachments(existing, att)
        existing_preview: str | None = row.state.get("preview_image_id")
        new_preview = resolve_preview_image_id(existing_preview, updated)
        await _patch_item_attachments(session, company_id, entity_id, user.id, updated, new_preview)
    return att


@router.delete("/{entity_id}/attachments/{att_id}", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Remove an attachment from an inventory item.")
async def delete_attachment(
    entity_id: str,
    att_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Remove one attachment from an item."""
    row = await _locked_item(session, company_id, entity_id)

    existing: list[dict] = row.state.get("attachments") or []
    updated = remove_attachment(existing, att_id)
    existing_preview: str | None = row.state.get("preview_image_id")
    new_preview = resolve_preview_image_id(existing_preview, updated, removed_id=att_id)
    await _patch_item_attachments(session, company_id, entity_id, user.id, updated, new_preview)
    await session.commit()


@router.put("/{entity_id}/attachments/{att_id}/preview", status_code=200, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Choose which attached image is shown as an item's picture.")
async def set_preview_image(
    entity_id: str,
    att_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Explicitly set preview_image_id for an item.

    The referenced attachment must exist and have type == "image".
    Returns {"preview_image_id": att_id}.
    """
    row = await _locked_item(session, company_id, entity_id)

    attachments: list[dict] = row.state.get("attachments") or []
    target = next((a for a in attachments if a["id"] == att_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_attachment_not_found"))
    if target["type"] != "image":
        raise HTTPException(status_code=422, detail=t("inventory.err_preview_image_id_can_only_set"))

    await _patch_item_attachments(session, company_id, entity_id, user.id, attachments, att_id)
    await session.commit()
    return {"preview_image_id": att_id}


@router.post("/attachments/bulk", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Attach files to many items at once from a ZIP archive whose file names match item SKUs.")
async def bulk_attach_legacy(
    request: Request,
    override_hero: bool = Query(False),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Deprecated: redirects to /items/files/bulk."""
    return await bulk_attach_files(request, override_hero=override_hero, company_id=company_id, user=user, session=session)


def _detect_tag_and_label(stem: str) -> tuple[str, str | None, bool]:
    """Parse a ZIP entry stem into (document_tag, label, is_hero_candidate).

    Markers (checked in priority order, last occurrence wins for ambiguous SKUs):
      -cert-   → certificates
      -spec-   → spec_sheets
      -safety- → safety_docs
      -360-    → view_360
      -img-    → product_images, not hero
      -doc-    → certificates (alias, backward compat)
    Bare SKU (no marker) → product_images, hero candidate
    """
    for marker, tag in (
        ("-cert-", "certificates"),
        ("-spec-", "spec_sheets"),
        ("-safety-", "safety_docs"),
        ("-360-", "view_360"),
        ("-img-", "product_images"),
        ("-doc-", "certificates"),
    ):
        idx = stem.rfind(marker)
        if idx != -1:
            sku_part = stem[:idx]
            label = stem[idx + len(marker):]
            return tag, label, False
    return "product_images", None, True  # bare SKU → hero candidate


@router.post("/files/bulk", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Attach files to many items at once from a ZIP archive whose file names match item SKUs.")
async def bulk_attach_files(
    request: Request,
    override_hero: bool = Query(False, description="If true, override existing hero image for matched items"),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Bulk-attach files from a ZIP archive via item.file.attached events.

    File naming convention inside the ZIP:
      <SKU>.jpg / .png / .webp        — hero product image (first bare image per SKU)
      <SKU>-img-<n>.<ext>             — additional product image (not hero)
      <SKU>-cert-<label>.<ext>        — certificates tag
      <SKU>-doc-<label>.<ext>         — certificates tag (alias for -cert-, backward compat)
      <SKU>-spec-<label>.<ext>        — spec_sheets tag
      <SKU>-safety-<label>.<ext>      — safety_docs tag
      <SKU>-360-<label>.<ext>         — view_360 tag

    Returns:
      {matched, unmatched, errors, report: [{sku, file, status, url, tag, is_hero}]}
    """
    async with uploaded_form(request, session) as form:
        return await _attach_archive(form["file"], override_hero, company_id, user, session)


async def _attach_archive(file, override_hero: bool, company_id, user, session: AsyncSession) -> dict:
    import mimetypes as _mt
    from starlette.datastructures import Headers as _Headers

    too_many = t("inventory.err_zip_too_many_files", max=_BULK_MAX_ENTRIES)
    if not zip_directory_fits(file.file):
        raise HTTPException(status_code=422, detail=too_many)
    try:
        zf = zipfile.ZipFile(file.file)
        entries = [info for info in zf.infolist() if not info.is_dir()]
        for info in entries:  # before any is read, so a zip is taken whole or not at all
            check_zip_member(info)
    except ZIP_ERRORS:
        raise HTTPException(status_code=422, detail=t("inventory.err_zip_invalid")) from None
    if len(entries) > _BULK_MAX_ENTRIES:
        raise HTTPException(status_code=422, detail=too_many)
    if sum(info.file_size for info in entries) > MAX_BULK_ARCHIVE_BYTES:
        raise HTTPException(status_code=422, detail=t("inventory.err_zip_too_large",
                                                       gb=MAX_BULK_ARCHIVE_BYTES // 1024 ** 3))

    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "item",
            )
        )
    ).scalars().all()
    sku_index: dict[str, Projection] = {
        str(r.state.get("sku", "")).strip().lower(): r
        for r in rows
        if r.state.get("sku")
    }

    matched = unmatched = 0
    errors: list[str] = []
    report: list[dict] = []
    # Track which SKUs have already had a hero assigned in this batch
    hero_assigned: set[str] = set()

    async with storing(session, company_id) as store:
        with zf:
            for info in sorted(entries, key=lambda i: i.filename):  # sorted for deterministic hero selection
                name = info.filename
                # Check the BASENAME, not the full ZIP path, so nested junk like
                # sub/.DS_Store is skipped too (the full name doesn't start with '.') — F5.
                base = _Path(name).name
                if base.startswith("__") or base.startswith("."):
                    continue

                stem = _Path(name).stem
                tag, label, is_hero_candidate = _detect_tag_and_label(stem)

                # SKU is always the stem up to the first marker (or full stem for bare)
                # _detect_tag_and_label returns the full stem as sku for bare files.
                # For marked files it returns sku_part inside the function but we need it here.
                # Re-derive sku_part:
                sku_part = stem
                for marker in ("-cert-", "-spec-", "-safety-", "-360-", "-img-", "-doc-"):
                    idx = stem.rfind(marker)
                    if idx != -1:
                        sku_part = stem[:idx]
                        break

                sku_key = sku_part.strip().lower()
                row = sku_index.get(sku_key)
                if row is None:
                    unmatched += 1
                    report.append({"sku": sku_part, "file": name, "status": "unmatched"})
                    continue

                meta = None
                try:
                    check_file_size(info.file_size)  # before anything is decompressed
                    raw = read_zip_member(zf, info)
                    guessed_mime = _mt.guess_type(name)[0] or "application/octet-stream"
                    upload = UploadFile(
                        file=io.BytesIO(raw),
                        filename=name.split("/")[-1],
                        headers=_Headers({"content-type": guessed_mime}),
                    )
                    meta = await store.upload(upload)

                    # Determine is_hero: hero candidate + no hero yet in batch +
                    # (no existing hero OR override_hero) + must be image MIME
                    is_image = guessed_mime.startswith("image/")
                    existing_hero = any(
                        f.get("is_hero") for f in (row.state.get(_STAGED_FILES) or [])
                    )
                    is_hero = (
                        is_hero_candidate
                        and is_image
                        and sku_key not in hero_assigned
                        and (not existing_hero or override_hero)
                    )
                    await attach_file(session, company_id, "item", row.entity_id, meta, user.id,
                                      document_tag=tag, is_hero=is_hero, description=label)
                    # Only an image that was attached takes the slot; one that failed leaves it to the next.
                    if is_hero:
                        hero_assigned.add(sku_key)
                    # NOTE: do NOT re-apply the event here. emit_event() ->
                    # ProjectionEngine.apply_event already appended the file to this
                    # same projection row (session identity map), so row.state is
                    # current for the next file on this SKU. Re-applying double-counts
                    # the file (two entries with the same file_id) — see F1.

                    matched += 1
                    report.append({"sku": sku_part, "file": name, "status": "ok",
                                    "url": meta.get("url", ""), "tag": tag, "is_hero": is_hero})
                except Exception as exc:
                    if meta is not None:
                        await store.discard(meta)
                    errors.append(f"{name}: {exc}")
                    report.append({"sku": sku_part, "file": name, "status": "error", "detail": str(exc)})

    return {"matched": matched, "unmatched": unmatched, "errors": errors, "report": report}


# ── New file-event endpoints (Phase 1: unified file system) ──────────────────

def _get_item_file(files: list[dict], file_id: str) -> dict:
    match = next((f for f in files if f.get("id") == file_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_file_not_found"))
    return match


@router.post("/{entity_id}/files", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Attach a file to an inventory item, with its tag and description.")
async def upload_item_file(
    entity_id: str,
    request: Request,
    document_tag: str | None = None,
    as_hero: bool = False,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Upload a file and attach it to an item via item.file.attached event. An image becomes the
    hero when the item has none yet, or when ``as_hero`` asks for it to replace the current one."""
    row = await get_item_projection(session, company_id, entity_id)

    async with uploaded_form(request, session) as form, storing(session, company_id) as store:
        try:
            meta = await store.upload(form["file"])
        except Refused as exc:
            raise HTTPException(status_code=413, detail=refusal_detail(exc)) from exc

        is_hero, document_tag = item_file_role(
            row.state.get("files", []), meta.get("mime", ""), as_hero=as_hero, document_tag=document_tag,
        )
        await attach_file(session, company_id, "item", entity_id, meta, user.id,
                          document_tag=document_tag, is_hero=is_hero)
    return {"file_id": meta["id"], **meta, "is_hero": is_hero}


@router.post("/{entity_id}/files/{file_id}/tag", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Change the tag of a file attached to an inventory item.")
async def tag_item_file(
    entity_id: str,
    file_id: str,
    document_tag: str = Form(""),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await get_item_projection(session, company_id, entity_id)
    f = _get_item_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.file.tagged",
        data={"entity_id": entity_id, "entity_type": "item", "file_id": file_id, "document_tag": document_tag, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    return (updated.state if updated else {}) | {"id": entity_id}


@router.patch("/{entity_id}/files/{file_id}/description", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Change the description of a file attached to an inventory item.")
async def update_item_file_description(
    entity_id: str,
    file_id: str,
    description: str = Form(""),
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await get_item_projection(session, company_id, entity_id)
    f = _get_item_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.file.description_updated",
        data={"entity_id": entity_id, "entity_type": "item", "file_id": file_id, "description": description, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": entity_id})
    return (updated.state if updated else {}) | {"id": entity_id}


@router.post("/{entity_id}/files/{file_id}/hero", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Make one attached image the featured picture of an inventory item.")
async def set_item_file_hero(
    entity_id: str,
    file_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Mark a file as the hero (featured) image. Must be an image MIME type."""
    row = await get_item_projection(session, company_id, entity_id)
    target = _get_item_file(row.state.get("files", []), file_id)
    if not target.get("mime", "").startswith("image/"):
        raise HTTPException(status_code=422, detail=t("inventory.err_main_image_not_image"))
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.file.hero_set",
        data={"entity_id": entity_id, "entity_type": "item", "file_id": file_id, "filename": target.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"preview_image_id": file_id}


@router.delete("/{entity_id}/files/{file_id}", status_code=204, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/inventory"}, summary="Delete a file attached to an inventory item.")
async def delete_item_file(
    entity_id: str,
    file_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("edit_inventory"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    row = await get_item_projection(session, company_id, entity_id)
    f = _get_item_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="item",
        event_type="item.file.deleted",
        data={"entity_id": entity_id, "entity_type": "item", "file_id": file_id, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()


async def _assert_image_visible(session: AsyncSession, company_id, role: str, row: Projection, match: dict) -> None:
    """An image file follows the image field's visibility for the item's category, the same
    rule that strips the item's image ids, so a role denied the image cannot fetch it."""
    if not str(match.get("mime", "")).startswith("image/"):
        return
    category = flatten_item(row.state, row.entity_id).get("category")
    schema = await get_effective_field_schema(session, company_id, category=category)
    if "thumbnail" in restricted_field_keys(role, schema):
        raise HTTPException(status_code=404, detail=t("inventory.err_file_not_found"))


@router.get("/{entity_id}/files/{file_id}/thumbnail", openapi_extra=agent_excluded("internal"))
async def item_file_thumbnail(
    entity_id: str,
    file_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("view_inventory"),
    role: str = Depends(get_current_role),
    session: AsyncSession = Depends(get_session),
):
    """Serve the small JPEG preview of an image file for the item list.

    The preview comes from storage under the id derived from the file; an image stored
    before thumbnails existed gets one made on first view. Until that succeeds there is
    no preview: the full original is never sent in its place."""
    from fastapi.responses import Response
    row = await get_item_projection(session, company_id, entity_id)
    files = row.state.get("files") or []
    atts = row.state.get("attachments") or []
    match = _get_item_file(files + atts, file_id)
    if not str(match.get("mime", "")).startswith("image/"):
        raise HTTPException(status_code=404, detail=t("inventory.err_file_not_image"))
    await _assert_image_visible(session, company_id, role, row, match)
    data = await get_or_create_thumbnail(session, str(company_id), match)
    if data is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_thumbnail_unavailable"))
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/{entity_id}/files/{file_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-field-visibility": True, "x-celerp-agent-download": "/items/{entity_id}/files/{file_id}/download"}, summary="Download a file attached to an inventory item.")
async def download_item_file(
    entity_id: str,
    file_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("view_inventory"),
    role: str = Depends(get_current_role),
    session: AsyncSession = Depends(get_session),
):
    from fastapi.responses import FileResponse
    row = await get_item_projection(session, company_id, entity_id)
    # Check new files first, fall back to old attachments
    files = row.state.get("files") or []
    atts = row.state.get("attachments") or []
    match = next((f for f in files + atts if f.get("id") == file_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_file_not_found"))
    await _assert_image_visible(session, company_id, role, row, match)
    url = match.get("url", "")
    # If stored as an absolute URL (cloud/S3 backend), redirect directly
    if url.startswith("http://") or url.startswith("https://"):
        from fastapi.responses import RedirectResponse as _Redir
        return _Redir(url)
    dest = local_attachment_url_path(str(company_id), url)
    if dest is None:
        raise HTTPException(status_code=404, detail=t("inventory.err_file_missing_on_disk"))
    return FileResponse(
        path=str(dest),
        filename=match["filename"],
        media_type=inert_media_type(match.get("mime")),
    )
