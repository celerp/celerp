# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""Received documents: what another business sent us, kept apart from our own books.

A received document is its own entity type, so lists, accounting, Doctor,
dashboards, reports and inventory never see it. Booking is the one explicit
step that creates something of ours: a local draft made through the normal
create path, with our own number, linked back to the received record.

Identity is exact: the sender's installation, the sender's company on it and
the sender's document id. Re-imports and refreshed links land on the same
received record. Revisions are tracked separately from identity. The
sender's revision number, when the bundle carries one, identifies a revision
and orders it: a repeat is a no-op, a newer one becomes current, an older one
arriving late is kept in history, and the same number with different content
is refused. Without a revision number, arrival order decides and content
equal to the current revision is a no-op.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid as _uuid
from datetime import datetime, timezone
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import refusal
from celerp.db import get_session, one_unit
from celerp.events.engine import emit_event, find_event_by_idempotency
from celerp.models.projections import Projection, shown_state
from celerp.services.auth import get_current_company_id, get_current_role, get_current_user
from celerp.services.company_lock import lock_company
from celerp.services.money import round_money
from celerp.services.permissions import get_current_company_settings, require_permission
from celerp.tax_regimes import CHARGE_TAX_LISTS, tax_entries
from celerp_docs.doc_money import STATED_TAXES_FIELD, line_tax_definition, list_totals
from ui.i18n import t

ENTITY_TYPE = "received_document"


class BookTarget(NamedTuple):
    kind: str  # "doc" or "list": which canonical create path books it
    type: str  # the doc_type or list_type it becomes


# What a received document becomes when booked. The sender's view of the deal
# flips to ours: their invoice is our bill, their purchase order is a
# quotation we answer with, their consignment out is our consignment in.
# Types missing here stay in Received for review only.
BOOK_TARGETS: dict[str, BookTarget] = {
    "invoice": BookTarget("doc", "bill"),
    "credit_note": BookTarget("doc", "debit_note"),
    "proforma": BookTarget("doc", "purchase_order"),
    "quotation": BookTarget("doc", "purchase_order"),
    "purchase_order": BookTarget("list", "quotation"),
    "memo": BookTarget("doc", "consignment_in"),
    "consignment_in": BookTarget("doc", "memo"),
}

# Revision states a received document can be in, derived at read time.
NOT_BOOKABLE = "not_bookable"
UNBOOKED = "unbooked"
BOOKED = "booked"
UPDATE_AVAILABLE = "update_available"
NEEDS_RECONCILIATION = "needs_reconciliation"
REVIEW_ONLY = "review_only"
SOURCE_CHANGED = "source_changed"

_MAX_SOURCE_ID = 256

router = APIRouter(dependencies=[Depends(get_current_user)])


# ---------------------------------------------------------------------------
# Identity and revision
# ---------------------------------------------------------------------------

# The installation a received e-invoice's source names: only the e-invoice import files under
# it, so a record that holds an e-invoice is revised only by a file the e-invoice checks pass.
EINVOICE_INSTALLATION = "en16931"


class SourceIdentity(NamedTuple):
    installation: str
    company: str
    document: str
    revision: str | None


def document_digest(document: dict) -> str:
    """Content digest of a sanitized document; equal digests mean the same revision."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, default=str).encode()).hexdigest()


def _source_str(value) -> str | None:
    return value.strip()[:_MAX_SOURCE_ID] if isinstance(value, str) and value.strip() else None


def source_identity(bundle: dict, link: str | None, digest: str) -> SourceIdentity:
    """Where a bundle came from.

    Stable identity comes from the bundle's source block: the sender's
    installation, the company on it (bundles from before companies were
    named leave it empty) and the document. Bundles without a source block
    fall back to the share page they were fetched from, then to the file's
    own content. These fields are untrusted: they only ever pick which
    received record an import lands on, never what anyone may access."""
    src = bundle.get("source")
    if isinstance(src, dict):
        inst, doc = _source_str(src.get("installation")), _source_str(src.get("document"))
        if inst and doc:
            rev = src.get("revision")
            rev_s = str(rev)[:64] if isinstance(rev, (str, int)) and not isinstance(rev, bool) else None
            return SourceIdentity(inst, _source_str(src.get("company")) or "", doc, rev_s)
    if link:
        return SourceIdentity("link", "", link[:_MAX_SOURCE_ID * 8], None)
    return SourceIdentity("file", "", digest, None)


def received_id(installation: str, company: str, document: str) -> str:
    key = f"{installation}\n{company}\n{document}".encode()
    return f"rcv:{hashlib.sha256(key).hexdigest()[:24]}"


def revision_key(rid: str, position: str, digest: str, link: str | None, company_id) -> str:
    """Key of one revision arriving through one link. ``position`` is the
    sender's revision, or for unnumbered revisions the local sequence it
    arrives after, so content that comes back after a change is a new arrival."""
    link_key = hashlib.sha256((link or "").encode()).hexdigest()[:16]
    return f"{rid}:r:{position}:{digest}:{link_key}:{company_id}"


def _sender_number(document: dict) -> str | None:
    return document.get("ref_id") or document.get("doc_number")


def _supersedes(new: str | None, current: str | None) -> bool:
    """Whether an arriving revision replaces the current one. Numeric sender
    revisions order; an older one arriving late is kept in history only.
    Unnumbered revisions go by arrival order."""
    if current is None or new is None:
        return True
    try:
        return int(new) > int(current)
    except ValueError:
        return True


def _is_repeat(state: dict, revision: str | None, digest: str) -> bool:
    """Whether an arrival adds nothing to the history: its sender revision is
    already recorded, or, unnumbered, its content is the current revision's."""
    if revision is not None:
        return any(r.get("sender_revision") == revision for r in state.get("revisions") or [])
    return digest == state.get("current_digest")


def apply_received_event(state: dict, event_type: str, data: dict) -> dict:
    """Projection handler for received_doc.* events."""
    s = dict(state)
    if event_type in ("received_doc.imported", "received_doc.revised"):
        # The latest link the document arrived through, even when its content is
        # unchanged: a refreshed link replaces one the sender has since revoked.
        if data.get("source_link"):
            s["source_link"] = data["source_link"]
        digest, revision = data["digest"], data.get("source_revision")
        if _is_repeat(s, revision, digest):
            return s
        document = data.get("document") or {}
        revisions = list(s.get("revisions") or [])
        seq = len(revisions) + 1
        revisions.append({
            "seq": seq,
            "digest": digest,
            "sender_revision": data.get("source_revision"),
            "received_at": data.get("received_at"),
            "total": document.get("total"),
            "doc_number": _sender_number(document),
        })
        s["revisions"] = revisions
        s.setdefault("source_installation", data.get("source_installation"))
        s.setdefault("source_company", data.get("source_company"))
        s.setdefault("source_document", data.get("source_document"))
        s.setdefault("first_received_at", data.get("received_at"))
        if not s.get("current_digest") or _supersedes(revision, s.get("current_revision")):
            s.update({
                "document": document,
                "current_seq": seq,
                "current_digest": digest,
                "current_revision": revision,
                "last_received_at": data.get("received_at"),
                "sender_name": document.get("company_name"),
                "doc_type": document.get("doc_type"),
                "sender_doc_number": _sender_number(document),
                "issue_date": document.get("issue_date"),
                "due_date": document.get("due_date"),
                "total": document.get("total"),
                "currency": document.get("currency"),
                "original": data.get("original"),
            })
    elif event_type == "received_doc.booked":
        s["booked"] = {
            "target_id": data["target_id"],
            "target_kind": data["target_kind"],
            "target_type": data["target_type"],
            "revision_seq": data["revision_seq"],
            "revision_digest": data["revision_digest"],
            "target_version": data["target_version"],
        }
    elif event_type in ("received_doc.draft_updated", "received_doc.reconciled"):
        # Updated from the revision, or reconciled with it by hand: either way
        # the draft now stands for this revision at this version.
        booked = dict(s.get("booked") or {})
        booked.update(
            revision_seq=data["revision_seq"],
            revision_digest=data["revision_digest"],
            target_version=data["target_version"],
        )
        s["booked"] = booked
    return s


def revision_state(state: dict, target: Projection | None) -> str:
    """Where a received document stands against the draft booked from it."""
    booked = state.get("booked")
    if not booked:
        return UNBOOKED if state.get("doc_type") in BOOK_TARGETS else NOT_BOOKABLE
    if booked.get("revision_digest") == state.get("current_digest"):
        return BOOKED
    if target is None or (target.state or {}).get("status") != "draft":
        return REVIEW_ONLY
    if not _fits(state, booked, target):
        return SOURCE_CHANGED
    if target.version == booked.get("target_version"):
        return UPDATE_AVAILABLE
    return NEEDS_RECONCILIATION


# ---------------------------------------------------------------------------
# Recording an import
# ---------------------------------------------------------------------------

async def record_received(
    session: AsyncSession,
    company_id,
    actor_id,
    *,
    bundle: dict,
    document: dict,
    link: str | None,
    original: dict | None = None,
) -> str:
    """Store a sanitized document in Received and return its id. Caller commits.

    The same revision over the same link changes nothing, and the same revision
    over a refreshed link only records the new link. ``original`` is the stored
    file the document was read from (store_file metadata), kept with the revision
    it brings; a repeat keeps the file of the revision it repeats."""
    digest = document_digest(document)
    source = source_identity(bundle, link, digest)
    rid = received_id(source.installation, source.company, source.document)
    # Two imports of one revision with different content must not both pass the
    # history check below: the second waits here and then reads the first.
    await lock_company(session, company_id)
    existing = await session.get(Projection, (company_id, rid), populate_existing=True)
    state = (existing.state or {}) if existing is not None else {}
    if source.revision is not None:
        if any(
            r.get("sender_revision") == source.revision and r.get("digest") != digest
            for r in state.get("revisions") or []
        ):
            raise HTTPException(
                status_code=422,
                detail=t("documents.err_revision_conflict"),
            )
        position = f"v{source.revision}"
    else:
        # A repeat of the current content keeps the position it first arrived at.
        seq = state.get("current_seq") or 0
        position = f"after{seq - 1 if _is_repeat(state, None, digest) else seq}"
    await emit_event(
        session,
        company_id=company_id,
        entity_id=rid,
        entity_type=ENTITY_TYPE,
        event_type="received_doc.revised" if existing is not None else "received_doc.imported",
        data={
            "source_installation": source.installation,
            "source_company": source.company,
            "source_document": source.document,
            "source_revision": source.revision,
            "source_link": link,
            "digest": digest,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "document": document,
            "original": original,
        },
        actor_id=actor_id,
        location_id=None,
        source="share_import",
        idempotency_key=revision_key(rid, position, digest, link, company_id),
        metadata_={},
    )
    return rid


# ---------------------------------------------------------------------------
# Source-managed fields
# ---------------------------------------------------------------------------

# Booking fills these from the received document, and Update draft keeps them
# in step with it, including clearing one the sender removed. Every other field
# on the draft is ours and is never touched. Nothing carries over that names an
# entity in the sender's system: no contact id, item id or SKU.
_COUNTERPARTY = {
    "contact_name": "company_name",
    "contact_email": "company_email",
    "contact_phone": "company_phone",
    "contact_billing_address": "company_address",
    "contact_tax_id": "company_tax_id",
}
# A document line carries its discount inside line_total and shows the percentage
# beside it; a list line keeps the percentage it was given.
_DOC_LINE_FIELDS = ("name", "description", "quantity", "unit", "unit_price", "discount_pct", "line_total", "taxes", "tax_rate", "pieces", "weight")
_LIST_LINE_FIELDS = ("name", "description", "quantity", "unit", "unit_price", "discount_pct", "line_total", "pieces", "weight")
# Amounts a document always holds, with the value an absent one has on create.
_DOC_TOTALS = {
    "subtotal": 0, "tax": 0, "total": 0, "doc_taxes": [], "shipping_taxes": [], "discount": 0,
    "discount_type": "flat", "discount_amount": 0, "shipping": 0, "tax_rate": 0,
}
_BILL_FIELDS = ("issue_date", "due_date", "payment_terms")


def _tax_rate(taxes) -> float | None:
    """A list holds its tax on the whole list as one header rate; the sender's document taxes
    collapse to their sum."""
    return sum(float(t.get("rate") or 0) for t in tax_entries(taxes)) or None


def _to_build(taxes):
    """A received document's taxes as a draft write takes them: a tax under a company code as its
    code_id, for the writer to build from the code (build_line_taxes), one with no code as the
    supplier declared it."""
    if not isinstance(taxes, list):
        return taxes
    return [{"code_id": tax["code_id"]} if isinstance(tax, dict) and tax.get("code_id") else tax for tax in taxes]


def _lines(document: dict, kind: str) -> list[dict]:
    fields = _LIST_LINE_FIELDS if kind == "list" else _DOC_LINE_FIELDS
    out = []
    for li in document.get("line_items") or []:
        line = {k: li[k] for k in fields if li.get(k) is not None}
        if "taxes" in line:
            line["taxes"] = _to_build(line["taxes"])
        if kind == "list":
            entries, rate = line_tax_definition(li)
            if entries:
                line["taxes"] = entries
            elif rate:
                line["tax_rate"] = float(rate)
        out.append(line)
    return out


def _figures(document: dict) -> tuple:
    """What a document's taxes make of its money: the totals and each tax's rate, base and
    amount over every tax list it holds."""
    from celerp.tax_regimes import doc_tax_lists
    from celerp_docs.doc_money import document_money

    doc = copy.deepcopy(document)
    money = document_money(doc, doc.get("line_items") or [], doc.get("currency"), keep_unrated_tax=False)
    doc.update(money)
    totals = {k: v for k, v in money.items() if not isinstance(v, list)}
    return totals, [[(tax.get("rate"), tax.get("base"), tax.get("amount")) for tax in tax_entries(taxes)]
                    for taxes in doc_tax_lists(doc)]


def classified(document: dict, settings: dict) -> dict:
    """The received document as it books today: each tax the supplier declared (its category as
    its code, its rate and share), on a line, the shipping or the document, under the company's
    one purchase code that charges the same tax on the issue date: the same rate, a 0% rate too,
    under the category the file states, on the same share of the amount (matching_tax,
    en16931.categories_of). A code is taken only when it charges the tax as declared: never a
    compound code (a declared tax is charged on the amount alone), and only while the document
    still computes the figures it was received with (its groups, tax, total and what is withheld),
    so a code made compound, withholding, or otherwise charging differently books nothing apart
    from the file. A tax no
    code charges that way, or several do, keeps the supplier's category and no code id, for the
    user to pick on the draft. Only a document read from an e-invoice states its groups
    (STATED_TAXES_FIELD) and its taxes' categories; a shared document's taxes are the sender's
    names and rates, booked as they are. The received document itself is never changed."""
    from celerp.exchange.en16931 import categories_of
    from celerp.localization.taxcodes import tax_share
    from celerp.tax_regimes import doc_tax_lists, line_tax, matching_tax, side_taxes, tax_day, taxes_for

    if not document.get(STATED_TAXES_FIELD):
        return document
    declared = _figures(document)
    out = copy.deepcopy(document)
    day = tax_day(out, settings.get("timezone"))
    codes = taxes_for(side_taxes(settings, "bill"), "bill")
    for taxes in doc_tax_lists(out):
        for i, tax in enumerate(taxes if isinstance(taxes, list) else []):
            if not isinstance(tax, dict):
                continue
            match = matching_tax(codes, "", float(tax.get("rate") or 0), day,
                                 categories_of(str(tax.get("code") or "")), tax_share(tax.get("base_fraction")))
            if match is None:
                continue
            snapshot = line_tax(match, day, "purchase")
            if snapshot.get("is_compound"):
                continue
            taxes[i] = snapshot
            try:
                held = _figures(out) == declared
            except HTTPException:
                held = False
            if not held:
                taxes[i] = tax
    return out


def managed_fields(document: dict, target: BookTarget) -> dict:
    """Every field the received document manages on a draft of this target,
    None where the sender left it empty."""
    fields: dict = {local: document.get(sender) for local, sender in _COUNTERPARTY.items()}
    fields["reference"] = _sender_number(document)
    fields["line_items"] = _lines(document, target.kind)
    fields["currency"] = document.get("currency")
    if target.kind == "list":
        # A list holds its tax as one rate per line or one header rate.
        fields["discount"] = document.get("discount") or 0
        fields["discount_type"] = document.get("discount_type") or "flat"
        fields["tax"] = _tax_rate(document.get("doc_taxes")) or document.get("tax_rate") or 0
        return fields
    for key, absent in _DOC_TOTALS.items():
        fields[key] = document.get(key) or absent
    for key in CHARGE_TAX_LISTS:
        fields[key] = _to_build(fields[key])
    fields[STATED_TAXES_FIELD] = document.get(STATED_TAXES_FIELD) or None
    if target.type == "bill":
        for key in _BILL_FIELDS:
            fields[key] = document.get(key) or None
    return fields


def unrepresentable(document: dict, target: BookTarget) -> dict | None:
    """Why a draft of this target cannot carry the document's money exactly, as a refusal
    the page links to a new quotation from, or None.

    A document keeps the sender's amounts as they are. A quotation list
    recomputes its own total from its lines, its discount and its taxes by the
    document rule, with no shipping and no document taxes beyond one header
    rate, so a revision it would total differently is refused rather than booked
    or applied with different money."""
    if target.kind != "list":
        return None
    currency = document.get("currency")
    total = round_money(document.get("total"), currency)
    list_total = round_money(list_totals(managed_fields(document, target))["total"], currency)
    if list_total == total:
        return None
    params = {"total": str(total), "list_total": str(list_total)}
    return {**refusal("documents.err_received_list_total", t("documents.err_received_list_total", **params), **params),
            "code": "received_list_total"}


def _fits(state: dict, booked: dict, target: Projection) -> bool:
    """Whether the current revision can update the booked draft: its type
    still books to the same kind of draft, in the draft's currency, and the
    draft can carry its money exactly."""
    kind = BookTarget(booked["target_kind"], booked["target_type"])
    return (
        BOOK_TARGETS.get(state.get("doc_type") or "") == kind
        and state.get("currency") == (target.state or {}).get("currency")
        and unrepresentable(state.get("document") or {}, kind) is None
    )


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------

async def _received_row(session: AsyncSession, company_id, rid: str) -> Projection:
    """The received document a request books or follows, read under the company lock as
    the previous holder left it, so a revision recorded meanwhile is the one judged."""
    await lock_company(session, company_id)
    row = await _fresh(session, company_id, rid)
    if row is None or row.entity_type != ENTITY_TYPE:
        raise HTTPException(status_code=404, detail=t("documents.err_received_not_found"))
    return row


async def _fresh(session: AsyncSession, company_id, entity_id: str) -> Projection | None:
    return (await session.execute(
        select(Projection)
        .where(Projection.company_id == company_id, Projection.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def _emit(session: AsyncSession, company_id, rid: str, event_type: str, data: dict, user, key: str) -> None:
    await emit_event(
        session, company_id=company_id, entity_id=rid, entity_type=ENTITY_TYPE,
        event_type=event_type, data=data, actor_id=user.id, location_id=None,
        source="api", idempotency_key=key, metadata_={},
    )


async def book(session: AsyncSession, company_id, rid: str, *, role: str, settings: dict, user) -> dict:
    """Create our own draft from a received document, at most once.

    The draft is made through the canonical create path for its kind, and the
    version recorded is the draft's own last event: the create, or the attach of the file the
    document was read from. The draft and the booked marker
    commit together, under the company lock the booking judged under. A document
    read from a file (an e-invoice) gives the draft its own copy of that file,
    tagged "original"; a file no longer in storage books the draft without it."""
    from celerp.services.attachments import storing
    from celerp_docs.routes import DocCreatePayload, ListCreatePayload, create_doc_record, create_list_record

    async with storing(session, company_id) as store:
        with one_unit(session):
            state = (await _received_row(session, company_id, rid)).state or {}
            if state.get("booked"):
                booked = state["booked"]
                return {"id": booked["target_id"], "kind": booked["target_kind"]}
            target = BOOK_TARGETS.get(state.get("doc_type") or "")
            if target is None:
                raise HTTPException(
                    status_code=422,
                    detail=t("documents.err_received_not_bookable"),
                )
            document = state.get("document") or {}
            if (reason := unrepresentable(document, target)) is not None:
                raise HTTPException(status_code=422, detail=reason)
            fields = {k: v for k, v in managed_fields(classified(document, settings), target).items()
                      if v is not None}
            common = {"status": "draft", "source_received_id": rid, "idempotency_key": f"book:{rid}:{company_id}"}
            if target.kind == "list":
                created = await create_list_record(
                    ListCreatePayload(list_type=target.type, **common, **fields),
                    company_id, role, settings, user, session, commit=False, origin="shared_document",
                )
            else:
                stated = fields.pop(STATED_TAXES_FIELD, None)
                created = await create_doc_record(
                    DocCreatePayload(doc_type=target.type, **common, **fields),
                    company_id, role, settings, user, session, commit=False, origin="shared_document",
                    stated_taxes=stated,
                )
            version = created["event_id"]
            if state.get("original"):
                attached = await _attach_original(session, company_id, store, state["original"], created["id"], rid,
                                                  user)
                version = attached.id if attached is not None else version
            await _emit(session, company_id, rid, "received_doc.booked", {
                "target_id": created["id"],
                "target_kind": target.kind,
                "target_type": target.type,
                "revision_seq": state["current_seq"],
                "revision_digest": state["current_digest"],
                "target_version": version,
            }, user, f"{rid}:booked:{company_id}")
    return {"id": created["id"], "kind": target.kind}


async def _attach_original(session: AsyncSession, company_id, store, original: dict, doc_id: str, rid: str,
                           user):
    """Attach to the draft ``doc_id`` its own copy of the file a received document was read from;
    the attach event, which is the draft's version after it, or None when the file is gone."""
    from celerp.services.attachments import MAX_FILE_BYTES, attach_file, get_backend

    content = await get_backend().read_stored(str(company_id), original["id"], original["mime"], MAX_FILE_BYTES)
    if not content:
        return None
    meta = await store.file(content, original["filename"], original["mime"])
    return await attach_file(session, company_id, "doc", doc_id, meta, user.id, document_tag="original",
                      idempotency_key=f"book:{rid}:original:{company_id}")


_NOT_DRAFT = "documents.err_booked_not_draft"
_NOT_UPDATABLE = {
    NEEDS_RECONCILIATION: "documents.err_draft_edited",
    SOURCE_CHANGED: "documents.err_revision_unfollowable",
    REVIEW_ONLY: _NOT_DRAFT,
}


async def update_draft(session: AsyncSession, company_id, rid: str, *, role: str, settings: dict, user) -> dict:
    """Apply the latest received revision to the untouched draft booked from it.

    The patch is a compare-and-set against the version recorded at booking or
    at the last update, so a local edit landing at the same moment wins and
    this call is rejected. The patch and the version followed commit together."""
    from celerp_docs.routes import DocPatch, _refuse_synced, write_doc_patch, write_list_patch

    with one_unit(session):
        state = (await _received_row(session, company_id, rid)).state or {}
        booked = state.get("booked")
        if not booked:
            raise HTTPException(status_code=409, detail=t("documents.err_book_first"))
        result = {"id": booked["target_id"], "kind": booked["target_kind"]}
        seq, digest = state["current_seq"], state["current_digest"]
        if booked["revision_digest"] == digest:
            return result
        patch_key = f"{rid}:update:{seq}:{company_id}"
        applied = await find_event_by_idempotency(session, company_id, patch_key)
        if applied is not None:
            version = applied.id
        else:
            target = await _fresh(session, company_id, booked["target_id"])
            status = revision_state(state, target)
            if status != UPDATE_AVAILABLE:
                raise HTTPException(status_code=409, detail=t(_NOT_UPDATABLE.get(status, "documents.err_book_first")))
            kind = BookTarget(booked["target_kind"], booked["target_type"])
            wanted = managed_fields(classified(state.get("document") or {}, settings), kind)
            current = target.state or {}
            changed = {k: {"old": current.get(k), "new": v} for k, v in wanted.items() if current.get(k) != v}
            version = booked["target_version"]
            if changed:
                patch = DocPatch(fields_changed=changed, idempotency_key=patch_key, expected_version=version)
                if kind.kind == "list":
                    patched = await write_list_patch(session, company_id, role, settings, user,
                                                     booked["target_id"], patch, origin="shared_document")
                else:
                    await _refuse_synced(session, company_id, booked["target_id"])
                    stated = changed.pop(STATED_TAXES_FIELD, None)
                    patch = DocPatch(fields_changed=changed, idempotency_key=patch_key, expected_version=version)
                    patched = await write_doc_patch(session, company_id, role, settings, user,
                                                    booked["target_id"], patch, origin="shared_document",
                                                    stated_taxes=None if stated is None else stated["new"] or [])
                version = patched["event_id"] or version
        await _emit(session, company_id, rid, "received_doc.draft_updated",
                    {"revision_seq": seq, "revision_digest": digest, "target_version": version},
                    user, f"{rid}:draft_updated:{seq}:{company_id}")
    await session.commit()
    return result


async def mark_reconciled(session: AsyncSession, company_id, rid: str, *, user) -> dict:
    """Record that the booked draft was brought in line with the current
    revision by hand. The draft itself is not touched: what is recorded is the
    revision it now stands for and its version at this moment, so a later
    sender revision is offered as a normal update again."""
    state = (await _received_row(session, company_id, rid)).state or {}
    booked = state.get("booked")
    if not booked:
        raise HTTPException(status_code=409, detail=t("documents.err_book_first"))
    result = {"id": booked["target_id"], "kind": booked["target_kind"]}
    seq, digest = state["current_seq"], state["current_digest"]
    if booked["revision_digest"] == digest:
        return result
    target = await _fresh(session, company_id, booked["target_id"])
    if target is None or (target.state or {}).get("status") != "draft":
        raise HTTPException(status_code=409, detail=t(_NOT_DRAFT))
    await _emit(session, company_id, rid, "received_doc.reconciled",
                {"revision_seq": seq, "revision_digest": digest, "target_version": target.version},
                user, f"{rid}:reconciled:{seq}:{target.version}:{company_id}")
    await session.commit()
    return result


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _target_summary(target: BookTarget | None) -> dict | None:
    return {"kind": target.kind, "type": target.type} if target is not None else None


def _summary(row: Projection, target: Projection | None) -> dict:
    s = row.state or {}
    return {
        "id": row.entity_id,
        "sender_name": s.get("sender_name"),
        "doc_type": s.get("doc_type"),
        "sender_doc_number": s.get("sender_doc_number"),
        "issue_date": s.get("issue_date"),
        "due_date": s.get("due_date"),
        "total": s.get("total"),
        "currency": s.get("currency"),
        "stated_paid": (s.get("document") or {}).get("stated_paid"),
        "first_received_at": s.get("first_received_at"),
        "last_received_at": s.get("last_received_at"),
        "revision_count": len(s.get("revisions") or []),
        "revision_state": revision_state(s, target),
        "book_target": _target_summary(BOOK_TARGETS.get(s.get("doc_type") or "")),
        "booked_id": (s.get("booked") or {}).get("target_id"),
        "booked_kind": (s.get("booked") or {}).get("target_kind"),
        "source_link": s.get("source_link"),
    }


async def _targets(session: AsyncSession, company_id, rows: list[Projection]) -> dict[str, Projection]:
    ids = [(r.state or {}).get("booked", {}).get("target_id") for r in rows]
    ids = [i for i in ids if i]
    if not ids:
        return {}
    found = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_id.in_(ids))
    )).scalars().all()
    return {p.entity_id: p for p in found}


@router.get("/docs/received", openapi_extra={"x-celerp-agent": True}, summary="List the documents other companies sent to this company, such as their invoices and bills.")
async def list_received(
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_documents"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = (await session.execute(
        select(Projection).where(Projection.company_id == company_id, Projection.entity_type == ENTITY_TYPE)
    )).scalars().all()
    targets = await _targets(session, company_id, rows)
    items = [_summary(r, targets.get(((r.state or {}).get("booked") or {}).get("target_id"))) for r in rows]
    items.sort(key=lambda i: i.get("last_received_at") or "", reverse=True)
    return {"items": items}


@router.get("/docs/received/{rid}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="Read one received document in full.")
async def get_received(
    rid: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("view_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _received_row(session, company_id, rid)
    targets = await _targets(session, company_id, [row])
    s = row.state or {}
    target = targets.get((s.get("booked") or {}).get("target_id"))
    return {
        **_summary(row, target),
        "document": shown_state(s.get("document") or {}, settings, role),
        "revisions": sorted(s.get("revisions") or [], key=lambda r: r.get("received_at") or "", reverse=True),
        "booked_status": (target.state or {}).get("status") if target is not None else None,
    }


@router.post("/docs/received/{rid}/book", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs/received", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Book a received document into the company's own records, such as turning a supplier's invoice into a bill.")
async def book_received(
    rid: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await book(session, company_id, rid, role=role, settings=settings, user=user)


@router.post("/docs/received/{rid}/update-draft", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs/received", "x-celerp-agent-result-permissions": ["set_sales_doc_prices", "view_contacts", "view_inventory_costs"]}, summary="Update the draft made from a received document after the sender changed it.")
async def update_received_draft(
    rid: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await update_draft(session, company_id, rid, role=role, settings=settings, user=user)


@router.post("/docs/received/{rid}/mark-reconciled", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs/received"}, summary="Mark a received document as matched to the company's own records.")
async def mark_received_reconciled(
    rid: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await mark_reconciled(session, company_id, rid, user=user)
