# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse

from celerp.accounting_roles import CONSIGNOR_FIELD, Refused, catalog_refusal, refusal, refusal_detail
from celerp.db import get_session
from celerp.events.engine import emit_event, find_event_by_idempotency
from celerp.localization.identity import checked_rows, document_day, identity_messages, printed_identity, refuse_stale
from celerp.localization.pack_fields import pack_field_messages
from celerp.localization.subdivision import check_subdivision
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.services.account_roles import current_settings
from celerp.services.attachments import (
    LOCAL_URL_PREFIX, attach_file, local_attachment_url_path, remove_attachment, storing, upload_body, uploaded_form,
)
from celerp.services.auth import AuthContext, get_auth_context, get_current_company_id, get_current_user
from celerp.connectors.shopify_compliance import EXPORT_PAGE as SHOPIFY_EXPORT_PAGE
from celerp.services.csv_export import csv_stream
from celerp.services.peer_import import peer_batch
from celerp.services.company_lock import lock_company, lock_projections
from celerp.services.currencies import require_email, require_phone
from celerp.services.permissions import assert_role_permission, locked_authority, read_authority, require_permission
from ui.i18n import refusal_text, t

from celerp.importers.results import REFUSED_STATUSES, BatchImportResult
from celerp.importers.sinks import register_sink
from celerp_contacts import services
from celerp_contacts.migration_sink import SINK
from celerp_contacts.references import lock_contacts, lock_referencing_records
from celerp_contacts.search import count_contacts, search_contacts
from celerp_contacts.services import CRMImportRecord
from ui.components.encode import inert_media_type

router = APIRouter(dependencies=[Depends(get_current_user)])


# ── Pydantic models ───────────────────────────────────────────────────────────

class ContactCreate(BaseModel):
    name: str
    company_name: str | None = None
    website: str | None = None
    currency: str | None = None
    email: str | None = None
    phone: str | None = None
    billing_address: str | None = None
    shipping_address: str | None = None
    contact_type: str = "customer"
    attributes: dict = Field(default_factory=dict)
    idempotency_key: str | None = None


class ContactUpdate(BaseModel):
    fields_changed: dict[str, dict] = Field(default_factory=dict)
    idempotency_key: str | None = None


class TagBody(BaseModel):
    tags: list[str]
    idempotency_key: str | None = None


class ContactNoteCreate(BaseModel):
    note: str
    idempotency_key: str | None = None


class ContactNoteUpdate(BaseModel):
    note: str
    idempotency_key: str | None = None


class ContactPersonCreate(BaseModel):
    name: str
    role: str | None = None
    email: str | None = None
    phone: str | None = None
    is_primary: bool = False


class ContactPersonUpdate(BaseModel):
    name: str | None = None
    role: str | None = None
    email: str | None = None
    phone: str | None = None
    is_primary: bool | None = None


class ContactAddressCreate(BaseModel):
    address_type: str = "billing"  # billing, shipping, other
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    subdivision: str | None = None
    attn: str | None = None
    is_default: bool = False


class ContactAddressUpdate(BaseModel):
    address_type: str | None = None
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None
    subdivision: str | None = None  # "" clears it
    attn: str | None = None
    is_default: bool | None = None


class CRMBatchImportRequest(BaseModel):
    records: list[CRMImportRecord] = Field(..., max_length=500)


# ── Contact CRUD ──────────────────────────────────────────────────────────────


async def _get_contact(session: AsyncSession, company_id, contact_id: str) -> Projection:
    """Canonical contact lookup: an id from another projection type is not a contact."""
    row = await session.get(Projection, {"company_id": company_id, "entity_id": contact_id})
    if row is None or row.entity_type != "contact":
        raise HTTPException(status_code=404, detail=catalog_refusal("contacts.err_contact_not_found"))
    return row


@router.post("/contacts", summary="Add a new customer or vendor after checking with the contact list that it does not exist yet.", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"})
async def create_contact(payload: ContactCreate, company_id: str = Depends(get_current_company_id), user=Depends(get_current_user), _: None = require_permission("edit_contacts"), session: AsyncSession = Depends(get_session)) -> dict:
    await lock_company(session, company_id)
    if payload.idempotency_key:
        replay = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if replay is not None:
            if replay.event_type != "crm.contact.created":
                raise HTTPException(status_code=409, detail=catalog_refusal("contacts.err_resubmitted"))
            return {"event_id": replay.id, "id": replay.entity_id}
    services.require_contact_fields(
        {"name": payload.name, "currency": payload.currency, "phone": payload.phone, "email": payload.email})
    entity_id = f"contact:{uuid.uuid4()}"
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=entity_id,
        entity_type="contact",
        event_type="crm.contact.created",
        data=payload.model_dump(exclude_none=True),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "id": entry.entity_id}


@router.get("/contacts", summary="Find customers and vendors by name, email, phone, company name or tag, or list them all.", dependencies=[require_permission("view_contacts")], openapi_extra={"x-celerp-agent": True})
async def list_contacts(
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    contact_type: str | None = None,
    include_deleted: bool = False,
    exclude_self: bool = Query(default=False, description="Leave out the company's own record."),
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    # Deterministic order (name, then unique id) so OFFSET pagination is stable - otherwise the
    # DB's arbitrary row order lets a contact be skipped between pages.
    filters = {"include_deleted": include_deleted, "contact_type": contact_type, "exclude_self": exclude_self}
    items = await search_contacts(session, company_id, q, limit=limit, offset=offset, **filters)
    return {"items": items, "total": await count_contacts(session, company_id, q, **filters)}


@router.get("/contacts/shopify-privacy-export", dependencies=[require_permission("view_contacts"), require_permission("import_export_data"), require_permission("view_documents")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": SHOPIFY_EXPORT_PAGE}, summary="Download what this company holds for a Shopify customer who asked the store for their data.")
async def shopify_privacy_export(
    company_id: str = Depends(get_current_company_id),
    customer: list[str] = Query(default=[], description="A customer the Shopify data request names, by Shopify customer id or email; repeat for each."),
    order: list[str] = Query(default=[], description="A Shopify order id the data request names; repeat for each."),
) -> StreamingResponse:
    """The download a customers/data_request notice links to: every field of each contact and
    order held for the customers it names (shopify_compliance.customer_export)."""
    from celerp.connectors.shopify_compliance import EXPORT_COLUMNS, customer_export
    rows = await customer_export(company_id, customer, order)
    return StreamingResponse(csv_stream(EXPORT_COLUMNS, rows), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=shopify-data-request.csv"})


@router.get("/contacts/{contact_id}", summary="Read one customer or vendor in full, with contact details, addresses, currency and tags.", dependencies=[require_permission("view_contacts")], openapi_extra={"x-celerp-agent": True})
async def get_contact(contact_id: str, company_id: str = Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    row = await _get_contact(session, company_id, contact_id)
    out = row.state | {"id": row.entity_id}
    if out.get("tax_ids") or out.get("attributes"):
        settings = await current_settings(session, company_id)
    if rows := out.get("tax_ids"):
        out["tax_id_messages"] = identity_messages(rows, settings)
    if attributes := out.get("attributes"):
        out["field_messages"] = pack_field_messages("contact", attributes, settings)
    return out


@router.patch("/contacts/{contact_id}", summary="Change details of an existing customer or vendor, such as their email, phone, address or currency.", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key",
                                                    "x-celerp-agent-result-permissions": ["edit_contacts", "manage_company_settings"]})
async def update_contact(contact_id: str, payload: ContactUpdate, company_id: str = Depends(get_current_company_id), user=Depends(get_current_user), _: None = require_permission("edit_contacts"), session: AsyncSession = Depends(get_session)) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    services.require_contact_write_fields(payload.fields_changed)
    if payload.idempotency_key:
        replay = await find_event_by_idempotency(session, company_id, payload.idempotency_key)
        if replay is not None:
            if replay.event_type != "crm.contact.updated" or replay.entity_id != contact_id:
                raise HTTPException(status_code=409, detail=catalog_refusal("contacts.err_resubmitted"))
            return {"event_id": replay.id}
    services.require_contact_fields({k: (c or {}).get("new") for k, c in payload.fields_changed.items()},
                                    row.state or {})
    out: dict = {}
    if {"attributes", "tax_ids"} & set(payload.fields_changed):
        settings = await current_settings(session, company_id)
    if (change := payload.fields_changed.get("attributes")) is not None:
        refuse_stale((row.state or {}).get("attributes") or {}, change.get("old_fingerprint"), "pack_fields.err_changed")
        out["field_messages"] = pack_field_messages("contact", change.get("new") or {}, settings)
    if (change := payload.fields_changed.get("tax_ids")) is not None:
        held = (row.state or {}).get("tax_ids") or []
        refuse_stale(held, change.get("old_fingerprint"), "tax_id.err_stale")
        change["new"] = checked_rows(change.get("new"), held, settings)
        out["tax_id_messages"] = identity_messages(change["new"], settings)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.updated",
        data=payload.model_dump(exclude_none=True),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, **out}


# ── Tags ──────────────────────────────────────────────────────────────────────

@router.post("/contacts/{contact_id}/tags", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-key": "idempotency_key"}, summary="Add or remove tags on a customer or vendor.")
async def tag_contact(contact_id: str, payload: TagBody, company_id: str = Depends(get_current_company_id), user=Depends(get_current_user), _: None = require_permission("edit_contacts"), session: AsyncSession = Depends(get_session)) -> dict:
    await _locked_contact(session, company_id, contact_id)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.tagged",
        data=payload.model_dump(exclude_none=True),
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


# ── Files ─────────────────────────────────────────────────────────────────────


async def _locked_contact(session: AsyncSession, company_id, contact_id: str) -> Projection:
    """The contact a change applies to, read once no other write to it is in flight."""
    row = (await lock_contacts(session, company_id, [contact_id])).get(contact_id)
    if row is None or row.entity_type != "contact":
        raise HTTPException(status_code=404, detail=catalog_refusal("error.record_not_found"))
    return row


async def _locked_identity_contact(session: AsyncSession, company_id, user, contact_id: str) -> Projection:
    """_locked_contact for a change to a contact's name, details, people or addresses. The
    company's own contact is its identity on every document, so changing it also takes the
    permission that guards the company's settings."""
    row = await _locked_contact(session, company_id, contact_id)
    if (row.state or {}).get("is_self"):
        await _require_identity_authority(session, company_id, user)
    return row


async def _require_identity_authority(session: AsyncSession, company_id, user) -> None:
    role, settings = await read_authority(session, company_id, user.id)
    assert_role_permission(settings, role, "manage_company_settings")


def _refuse_own_contact(rows) -> None:
    """The company's own contact is never deleted or merged away: documents name it as the sender."""
    if any((row.state or {}).get("is_self") for row in rows):
        raise HTTPException(status_code=422, detail=catalog_refusal("contacts.err_own_contact_kept"))


def _get_contact_file(files: list[dict], file_id: str) -> dict:
    match = next((f for f in files if f.get("id") == file_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=t("contacts.err_file_not_found"))
    return match


@router.post("/contacts/{contact_id}/files", openapi_extra={**upload_body(), "x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts"}, summary="Attach a file to a customer or vendor, such as a contract or ID document.")
async def upload_contact_file(
    contact_id: str,
    request: Request,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    async with uploaded_form(request, session) as form, storing(session, company_id) as store:
        try:
            meta = await store.upload(form["file"])
        except Refused as exc:
            raise HTTPException(status_code=413, detail=refusal_detail(exc))
        # Read after the upload so a contact deleted meanwhile, or an uploader who has
        # lost access, leaves no file behind.
        await _locked_contact(session, company_id, contact_id)
        entry = await attach_file(session, company_id, "contact", contact_id, meta, user.id)
    return {"event_id": entry.id, **meta}


@router.post("/contacts/{contact_id}/files/{file_id}/tag", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts"}, summary="Change the tag of a file attached to a customer or vendor.")
async def tag_contact_file(
    contact_id: str,
    file_id: str,
    document_tag: str = Form(""),
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Update the document_tag on an existing uploaded file."""
    row = await _locked_contact(session, company_id, contact_id)
    f = _get_contact_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.file_tagged",
        data={"entity_id": contact_id, "entity_type": "contact", "file_id": file_id, "document_tag": document_tag, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": contact_id})
    return (updated.state if updated else {}) | {"id": contact_id}


@router.patch("/contacts/{contact_id}/files/{file_id}/description", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts"}, summary="Change the description of a file attached to a customer or vendor.")
async def update_contact_file_description(
    contact_id: str,
    file_id: str,
    description: str = Form(""),
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_contact(session, company_id, contact_id)
    f = _get_contact_file(row.state.get("files", []), file_id)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.file_description_updated",
        data={"entity_id": contact_id, "entity_type": "contact", "file_id": file_id, "description": description, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": contact_id})
    return (updated.state if updated else {}) | {"id": contact_id}


@router.get("/contacts/{contact_id}/files/{file_id}", dependencies=[require_permission("view_contacts")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/contacts/{contact_id}/files/{file_id}/download"}, summary="Download a file attached to a customer or vendor.")
async def download_contact_file(
    contact_id: str,
    file_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> FileResponse:
    row = await session.get(Projection, {"company_id": company_id, "entity_id": contact_id})
    if row is None or row.entity_type != "contact":
        raise HTTPException(status_code=404, detail=t("error.record_not_found"))

    match = _get_contact_file(row.state.get("files", []), file_id)
    url = match.get("url", "")
    # Local backend: url = /static/attachments/<company_id>/<file>
    # Legacy records (pre-fix) have no url stored; reconstruct from file_id + filename.
    if not url:
        ext = Path(match.get("filename", "")).suffix
        url = f"{LOCAL_URL_PREFIX}{company_id}/{file_id}{ext}"
    dest = local_attachment_url_path(str(company_id), url)
    if dest is None:
        raise HTTPException(status_code=404, detail=t("contacts.err_file_missing"))

    return FileResponse(
        path=str(dest),
        filename=match["filename"],
        media_type=inert_media_type(match.get("mime")),
    )


@router.delete("/contacts/{contact_id}/files/{file_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts"}, summary="Delete a file attached to a customer or vendor.")
async def delete_contact_file(
    contact_id: str,
    file_id: str,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_contact(session, company_id, contact_id)
    f = _get_contact_file(row.state.get("files", []), file_id)

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.file_deleted",
        data={"entity_id": contact_id, "entity_type": "contact", "file_id": file_id, "filename": f.get("filename")},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    updated = await session.get(Projection, {"company_id": company_id, "entity_id": contact_id})
    return (updated.state if updated else {}) | {"id": contact_id}


# ── Notes ─────────────────────────────────────────────────────────────────────

async def _locked_note(session: AsyncSession, company_id, contact_id: str, note_id: str) -> None:
    """Hold the live note ``note_id`` of this contact, read once no other write to the contact
    or the note is in flight. Any other id is refused, so an edit or removal is never
    written onto another contact's note, another kind of record, or a note that is gone."""
    rows = await lock_projections(session, company_id, [contact_id, note_id])
    contact = rows.get(contact_id)
    if contact is None or contact.entity_type != "contact":
        raise HTTPException(status_code=404, detail=t("error.record_not_found"))
    note = rows.get(note_id)
    if note is None or note.entity_type != "contact_note" or note.state.get("contact_id") != contact_id \
            or note.state.get("deleted"):
        raise HTTPException(status_code=404, detail=refusal(
            "contacts.note_not_found",
            "That note is not on this contact. Select Try again to see its notes, then "
            "edit or remove one of those."))


@router.get("/contacts/{contact_id}/notes", dependencies=[require_permission("view_contacts")], openapi_extra={"x-celerp-agent": True}, summary="List the notes written on a customer or vendor, newest first.")
async def list_contact_notes(
    contact_id: str,
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    rows = (
        await session.execute(
            select(Projection).where(
                Projection.company_id == company_id,
                Projection.entity_type == "contact_note",
            )
        )
    ).scalars().all()
    notes = []
    for r in rows:
        state = r.state
        if state.get("contact_id") == contact_id and not state.get("deleted"):
            notes.append(state | {"id": r.entity_id})
    notes.sort(key=lambda n: n.get("created_at") or "", reverse=True)
    return notes


@router.post("/contacts/{contact_id}/notes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-key": "idempotency_key"}, summary="Add a note to a customer or vendor.")
async def add_contact_note(
    contact_id: str,
    payload: ContactNoteCreate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_contact(session, company_id, contact_id)

    note_id = f"note:{uuid.uuid4()}"
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=note_id,
        entity_type="contact_note",
        event_type="crm.contact.note_added",
        data={
            "contact_id": contact_id,
            "note_id": note_id,
            "note": payload.note,
            "author_id": str(user.id),
            "author_name": getattr(user, "name", None) or user.email,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "id": note_id}


@router.patch("/contacts/{contact_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-key": "idempotency_key"}, summary="Change the text of a note on a customer or vendor.")
async def update_contact_note(
    contact_id: str,
    note_id: str,
    payload: ContactNoteUpdate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _locked_note(session, company_id, contact_id, note_id)

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=note_id,
        entity_type="contact_note",
        event_type="crm.contact.note_updated",
        data={
            "contact_id": contact_id,
            "note_id": note_id,
            "note": payload.note,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=payload.idempotency_key or str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.delete("/contacts/{contact_id}/notes/{note_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts"}, summary="Delete a note from a customer or vendor.")
async def delete_contact_note(
    contact_id: str,
    note_id: str,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _locked_note(session, company_id, contact_id, note_id)

    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=note_id,
        entity_type="contact_note",
        event_type="crm.contact.note_removed",
        data={"contact_id": contact_id, "note_id": note_id},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


# ── People ────────────────────────────────────────────────────────────────────

@router.post("/contacts/{contact_id}/people", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Add a contact person to a customer or vendor, with their name, role, email and phone.")
async def add_contact_person(
    contact_id: str,
    payload: ContactPersonCreate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    require_phone(payload.phone)
    require_email(payload.email)
    person_id = f"person:{uuid.uuid4()}"
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.person_added",
        data={"person_id": person_id, **payload.model_dump(exclude_none=True)},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "person_id": person_id}


@router.patch("/contacts/{contact_id}/people/{person_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Change the details of a contact person at a customer or vendor.")
async def update_contact_person(
    contact_id: str,
    person_id: str,
    payload: ContactPersonUpdate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    person = next((p for p in row.state.get("people") or [] if p.get("person_id") == person_id), {})
    if payload.phone != person.get("phone"):
        require_phone(payload.phone)
    if payload.email != person.get("email"):
        require_email(payload.email)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.person_updated",
        data={"person_id": person_id, **payload.model_dump(exclude_none=True)},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.delete("/contacts/{contact_id}/people/{person_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Remove a contact person from a customer or vendor.")
async def remove_contact_person(
    contact_id: str,
    person_id: str,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.person_removed",
        data={"person_id": person_id},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


# ── Addresses ─────────────────────────────────────────────────────────────────

@router.post("/contacts/{contact_id}/addresses", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Add an address to a customer or vendor, such as a billing or shipping address.")
async def add_contact_address(
    contact_id: str,
    payload: ContactAddressCreate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    check_subdivision(payload.model_dump(), await current_settings(session, company_id))
    address_id = f"address:{uuid.uuid4()}"
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.address_added",
        data={"address_id": address_id, **payload.model_dump(exclude_none=True)},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id, "address_id": address_id}


@router.patch("/contacts/{contact_id}/addresses/{address_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Change an address of a customer or vendor.")
async def update_contact_address(
    contact_id: str,
    address_id: str,
    payload: ContactAddressUpdate,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    held = next((a for a in (row.state or {}).get("addresses") or [] if a.get("address_id") == address_id), {})
    check_subdivision({**held, **payload.model_dump(exclude_none=True)}, await current_settings(session, company_id))
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.address_updated",
        data={"address_id": address_id, **payload.model_dump(exclude_none=True)},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}


@router.delete("/contacts/{contact_id}/addresses/{address_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Remove an address from a customer or vendor.")
async def remove_contact_address(
    contact_id: str,
    address_id: str,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _locked_identity_contact(session, company_id, user, contact_id)
    entry = await emit_event(
        session,
        company_id=company_id,
        entity_id=contact_id,
        entity_type="contact",
        event_type="crm.contact.address_removed",
        data={"address_id": address_id},
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )
    await session.commit()
    return {"event_id": entry.id}



# ── Import endpoints (CIF) ───────────────────────────────────────────────────

@router.post("/contacts/import", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "idempotency_key"}, summary="Import one contact record from another system.")
async def import_contact(
    body: CRMImportRecord,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Accept only the canonical contact-create CIF snapshot transport. A contact that
    already exists is updated, as in the batch import."""
    if body.event_type != "crm.contact.created":
        raise HTTPException(status_code=422, detail=t("contacts.err_event_type_event_type_not_import", event_type=f'{body.event_type!r}'))
    await locked_authority(session, company_id, user.id, ("edit_contacts", "import_export_data"))
    replay = await find_event_by_idempotency(session, company_id, body.idempotency_key)
    if replay is not None:
        if replay.event_type != "crm.contact.created" or replay.entity_id != body.entity_id:
            raise HTTPException(status_code=409, detail=t("contacts.err_resubmitted"))
    record = (await services.import_contact_records(session, company_id, user.id, [body], match_identity=True)).records[0]
    if record.status in REFUSED_STATUSES:
        raise HTTPException(status_code=409 if record.status == "rejected" else 422, detail=t("contacts.err_import_refused", reason=refusal_text(record.message)))
    await session.commit()
    event_id = await session.scalar(
        select(func.max(LedgerEntry.id)).where(LedgerEntry.company_id == company_id, LedgerEntry.entity_id == record.entity_id)
    )
    return {"event_id": event_id, "id": record.entity_id, "status": record.status,
            "idempotency_hit": replay is not None and record.status == "skipped"}



# ── CSV export ────────────────────────────────────────────────────────────────

@router.get("/contacts/export/csv", dependencies=[require_permission("view_contacts"), require_permission("import_export_data")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-download": "/crm/export/csv"}, summary="Download the contact list as a CSV file.")
async def export_contacts_csv(
    company_id: str = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
    q: str | None = None,
    selected: list[str] = Query(default=[]),
) -> StreamingResponse:
    rows = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_type == "contact")
    )).scalars().all()
    contacts = [r.state | {"entity_id": r.entity_id} for r in rows]
    if selected:
        selected_set = set(selected)
        contacts = [c for c in contacts if c.get("entity_id") in selected_set]
    elif q:
        ql = q.lower()
        contacts = [c for c in contacts if ql in str(c.get("name", "")).lower() or ql in str(c.get("email", "")).lower()]

    # tax_id is the number in force today; tax_ids every dated row, as JSON the import reads back.
    _COLS = ["entity_id", "name", "phone", "email", "billing_address", "tax_id", "tax_ids", "credit_limit", "contact_type"]
    settings = await current_settings(session, company_id)
    today = document_day(None, settings)

    def _row(c: dict) -> dict:
        rows = c.get("tax_ids") or []
        return c | {"tax_id": printed_identity(rows, settings, today), "tax_ids": json.dumps(rows) if rows else ""}

    return StreamingResponse(
        csv_stream(_COLS, (_row(c) for c in contacts)),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=contacts.csv"},
    )


class BulkContactDeleteBody(BaseModel):
    contact_ids: list[str]


@router.post("/contacts/bulk/delete", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-selection": "contact_ids"}, summary="Delete several customers or vendors at once.")
async def bulk_delete_contacts(
    payload: BulkContactDeleteBody,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not payload.contact_ids:
        raise HTTPException(status_code=422, detail=t("contacts.err_none_selected"))

    # Lock the contacts before scanning their references, the order a Document or List
    # selection takes, so no new reference can commit between the scan and the tombstone.
    locked = await lock_contacts(session, company_id, payload.contact_ids)
    contact_rows = []
    for cid in payload.contact_ids:
        row = locked.get(cid)
        if row is None or row.state.get("deleted"):
            raise HTTPException(status_code=404, detail=t("contacts.err_selected_not_found"))
        contact_rows.append(row)
    _refuse_own_contact(contact_rows)

    # Block deletion if any Document, List or Deal (regardless of status) names the contact.
    # Provide a detailed breakdown by type so the user knows exactly what's linked.
    # blocking: {contact_id: {doc_type or list_type: count}}
    blocking: dict[str, dict[str, int]] = {}
    for dr in await lock_referencing_records(
            session, company_id, payload.contact_ids, entity_types=("doc", "list", "deal")):
        cid = dr.state["contact_id"]
        kind = dr.state.get("doc_type") or dr.state.get("list_type") or dr.entity_type
        blocking.setdefault(cid, {})
        blocking[cid][kind] = blocking[cid].get(kind, 0) + 1
    if blocking:
        names = {r.entity_id: r.state.get("name", r.entity_id) for r in contact_rows}
        parts = []
        for cid, type_counts in blocking.items():
            summary = ", ".join(f"{n} {dt}(s)" for dt, n in sorted(type_counts.items()))
            parts.append(f"{names.get(cid, cid)}: {summary}")
        raise HTTPException(status_code=422, detail=t("contacts.err_delete_linked", records="; ".join(parts)))

    for row in contact_rows:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=row.entity_id,
            entity_type="contact",
            event_type="crm.contact.updated",
            data={"fields_changed": {"deleted": {"new": True}}},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
    await session.commit()
    return {"deleted": len(contact_rows)}


class ContactMergeBody(BaseModel):
    target_contact_id: str
    source_contact_ids: list[str]


async def merge_contacts_service(
    session: AsyncSession,
    company_id: str,
    actor_id,
    target_contact_id: str,
    source_contact_ids: list[str],
    *,
    legacy_self: bool = False,
) -> dict:
    """Merge source contacts into the target: union people/addresses/tags onto the winner, tombstone the
    sources (deleted + merged_into), and re-point every Document, List and deal referencing a source to
    the winner. Every contact involved is locked first, in sorted id order, then the referencing records.
    The company's own contact is never merged away, and merging into it takes the permission that
    guards the company's settings, both checked on the locked records; only merge_legacy_self_vendor
    passes ``legacy_self``. Emits events only (the caller commits), so it is replay-safe."""
    from types import SimpleNamespace
    payload = SimpleNamespace(target_contact_id=target_contact_id, source_contact_ids=source_contact_ids)
    user = SimpleNamespace(id=actor_id)
    # 1. Validate inputs
    if not payload.source_contact_ids:
        raise HTTPException(status_code=422, detail=t("contacts.err_merge_no_sources"))
    if payload.target_contact_id in payload.source_contact_ids:
        raise HTTPException(status_code=422, detail=t("contacts.err_merge_into_itself"))

    locked = await lock_contacts(session, company_id, [payload.target_contact_id, *payload.source_contact_ids])
    if not legacy_self:
        _refuse_own_contact([locked[sid] for sid in payload.source_contact_ids if sid in locked])
        if payload.target_contact_id in locked and (locked[payload.target_contact_id].state or {}).get("is_self"):
            await _require_identity_authority(session, company_id, user)

    # 2. Validate target
    target_row = locked.get(payload.target_contact_id)
    if target_row is None:
        raise HTTPException(status_code=404, detail=t("contacts.err_merge_target_not_found"))
    if target_row.state.get("deleted"):
        raise HTTPException(status_code=422, detail=t("contacts.err_merge_target_deleted"))

    # 3. Validate sources
    source_rows = []
    for sid in payload.source_contact_ids:
        row = locked.get(sid)
        if row is None:
            raise HTTPException(status_code=404, detail=t("contacts.err_merge_source_not_found"))
        if row.state.get("deleted"):
            raise HTTPException(status_code=422, detail=t("contacts.err_merge_source_deleted"))
        if row.state.get("merged_into"):
            raise HTTPException(
                status_code=422,
                detail=t("contacts.err_merge_source_merged"),
            )
        source_rows.append(row)

    warnings: list[str] = []
    winner = target_row.state
    winner_name = winner.get("name", "")

    # Currency mismatch warning
    winner_currency = winner.get("currency") or ""
    for row in source_rows:
        src_currency = row.state.get("currency") or ""
        if src_currency and winner_currency and src_currency != winner_currency:
            warnings.append(
                f"Currency mismatch: winner currency '{winner_currency}' applies to contact record; "
                "existing documents keep their own currencies."
            )
            break

    # 4. Compute merged people (deduplicate by email, then by name)
    def _email_key(p: dict) -> str:
        return (p.get("email") or "").lower().strip()

    def _name_key(p: dict) -> str:
        return (p.get("name") or "").lower().strip()

    merged_people = list(winner.get("people") or [])
    existing_emails = {_email_key(p) for p in merged_people if _email_key(p)}
    existing_names = {_name_key(p) for p in merged_people if not _email_key(p) and _name_key(p)}
    for row in source_rows:
        for p in (row.state.get("people") or []):
            ek = _email_key(p)
            nk = _name_key(p)
            if ek:
                if ek not in existing_emails:
                    merged_people.append(p)
                    existing_emails.add(ek)
            elif nk and nk not in existing_names:
                merged_people.append(p)
                existing_names.add(nk)

    # 5. Compute merged addresses (deduplicate by line1 + postcode)
    def _addr_key(a: dict) -> tuple:
        return (
            (a.get("line1") or "").lower().strip(),
            (a.get("postcode") or a.get("postal_code") or "").lower().strip(),
        )

    merged_addresses = list(winner.get("addresses") or [])
    existing_addr_keys = {_addr_key(a) for a in merged_addresses}
    for row in source_rows:
        for a in (row.state.get("addresses") or []):
            ak = _addr_key(a)
            if ak not in existing_addr_keys:
                merged_addresses.append(a)
                existing_addr_keys.add(ak)

    # 6. Compute merged tags
    all_tags = list(set(winner.get("tags") or []))
    for row in source_rows:
        for tag in (row.state.get("tags") or []):
            if tag not in all_tags:
                all_tags.append(tag)
    merged_tags = sorted(all_tags)

    # 7. Emit single crm.contact.merged event on winner (carries all merged data)
    await emit_event(
        session,
        company_id=company_id,
        entity_id=payload.target_contact_id,
        entity_type="contact",
        event_type="crm.contact.merged",
        data={
            "source_contact_ids": payload.source_contact_ids,
            "merged_people": merged_people,
            "merged_addresses": merged_addresses,
            "merged_tags": merged_tags,
        },
        actor_id=user.id,
        location_id=None,
        source="api",
        idempotency_key=str(uuid.uuid4()),
        metadata_={},
    )

    # 8. Tombstone sources
    for row in source_rows:
        await emit_event(
            session,
            company_id=company_id,
            entity_id=row.entity_id,
            entity_type="contact",
            event_type="crm.contact.updated",
            data={"fields_changed": {
                "deleted": {"new": True},
                "merged_into": {"new": payload.target_contact_id},
            }},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )

    # 9. Re-point Documents and Lists (contact_id + contact_name, regardless of status).
    source_ids = set(payload.source_contact_ids)
    docs_updated = 0
    for dr in await lock_referencing_records(session, company_id, source_ids):
        await emit_event(
            session,
            company_id=company_id,
            entity_id=dr.entity_id,
            entity_type=dr.entity_type,
            event_type=f"{dr.entity_type}.updated",
            data={"fields_changed": {
                "contact_id": {"old": dr.state["contact_id"], "new": payload.target_contact_id},
                "contact_name": {"old": dr.state.get("contact_name"), "new": winner_name},
            }},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )
        docs_updated += 1

    # 10. Deals use their optional module's crm.deal projection handler, but share
    # the same deterministic reference lock when that projection is present.
    for dr in await lock_referencing_records(
            session, company_id, source_ids, entity_types=("deal",)):
        await emit_event(
            session,
            company_id=company_id,
            entity_id=dr.entity_id,
            entity_type="deal",
            event_type="crm.deal.updated",
            data={"fields_changed": {
                "contact_id": {"old": dr.state["contact_id"], "new": payload.target_contact_id},
            }},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )

    # 11. Consigned stock records the consignor it is owed to (the consignor of record),
    # which follows the merge like the consignment that received it.
    for dr in await lock_referencing_records(
            session, company_id, source_ids, entity_types=("item",), field=CONSIGNOR_FIELD):
        await emit_event(
            session,
            company_id=company_id,
            entity_id=dr.entity_id,
            entity_type="item",
            event_type="item.updated",
            data={"fields_changed": {
                CONSIGNOR_FIELD: {"old": dr.state[CONSIGNOR_FIELD], "new": payload.target_contact_id},
            }},
            actor_id=user.id,
            location_id=None,
            source="api",
            idempotency_key=str(uuid.uuid4()),
            metadata_={},
        )

    # 12. Notes: NOT re-parented. Contact detail page queries merged_from IDs.
    # No events emitted for notes.

    return {
        "merged_into": payload.target_contact_id,
        "sources_merged": len(source_rows),
        "docs_updated": docs_updated,
        "warnings": warnings,
    }


async def merge_legacy_self_vendor(session: AsyncSession, company_id, actor_id, winner_id: str,
                                   vendor_id: str) -> dict:
    """The self-contact migration's merge: the company's registration vendor record folds into
    its registration customer record, which is the company's own contact. The migration names
    both by their registration keys, so it alone may merge a record carrying the company's
    identity."""
    return await merge_contacts_service(session, company_id, actor_id, winner_id, [vendor_id], legacy_self=True)


@router.post("/contacts/merge", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/crm/import/contacts", "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="Merge duplicate contacts into one, moving their documents and history onto the contact that is kept.")
async def merge_contacts(
    payload: ContactMergeBody,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    result = await merge_contacts_service(
        session, company_id, actor_id=user.id,
        target_contact_id=payload.target_contact_id,
        source_contact_ids=payload.source_contact_ids,
    )
    await session.commit()
    return result


def setup_api_routes(app) -> None:
    app.include_router(router, prefix="/crm", tags=["crm"])
    register_sink(SINK)


# ── Batch import endpoints (CIF) ─────────────────────────────────────────────

@router.post("/contacts/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of contacts, creating new ones and updating those that already exist.")
async def batch_import_contacts(
    body: CRMBatchImportRequest,
    company_id: str = Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("edit_contacts"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(get_auth_context),
) -> BatchImportResult:
    """Batch-import CIF contact records: a new contact is created, an existing one updated,
    an unchanged one skipped. Max 500 per call."""
    if (peer := await peer_batch(auth, session, body.records)) is not None:
        return BatchImportResult(**peer)
    await locked_authority(session, company_id, user.id, ("edit_contacts", "import_export_data"))
    outcome = await services.import_contact_records(session, company_id, user.id, body.records, match_identity=True)
    await session.commit()
    return BatchImportResult(**outcome.route_counts())
