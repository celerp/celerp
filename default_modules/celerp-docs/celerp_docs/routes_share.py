# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

"""Document sharing: share links and read-only document pages.

How a share works:
  1. The sender shares a document (POST /docs/{id}/share) and gets a link to a
     read-only page for it.
  2. That page has an Import button for recipients who use Celerp.
  3. The recipient pastes the link into their own Celerp (POST /docs/import-link?link=).
  4. The document arrives under Received, apart from the recipient's own books,
     until they book it as a local draft.
  5. When the sender's Celerp is not reachable from the recipient, the page offers
     the document as a file to download and import instead.

Only the document types a recipient can import can be shared. The sender can
revoke a link at any time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import uuid as _uuid
from datetime import date as _date, datetime, time as _time, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, catalog_refusal, refusal_detail
from celerp.config import settings
from celerp.db import get_session
from celerp.downloads import content_disposition
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.models.share import DocShareToken, is_active as share_is_active
from celerp.schemas.numbers import within_money_limit
from celerp.services.auth import get_current_company_id, get_current_user
from celerp.services.company_lock import end_before_waiting, lock_company
from celerp.services.money import document_line_amount, round_money, to_decimal, to_float, to_stored_float
from celerp.services.permissions import get_current_company_settings, require_permission
from celerp.services.outbound_url import validate_public_base_url
from celerp.output.doc_print import (
    IMPORT_ACCEPT_URL, INVOICE_LAYOUT_DOC_TYPES,
    import_accept_url, render_doc_print_html,
)
from celerp.output.share_render import _not_found_page
from celerp.output.document_context import letterhead_fields, prepare_document_output
from celerp.tax_regimes import doc_tax_lists, line_tax_unset, tax_text, unreadable_tax
from celerp_docs import received
from celerp_docs.doc_constants import SHAREABLE_DOC_TYPES, is_shareable, share_doc_type
from celerp_docs.doc_money import (STATED_TAXES_FIELD, UnratedTaxError, code_claims, computable_tax, document_money,
                                   refuse_negative_taxes, stated_tax_groups)
from celerp.localization.taxcodes import LineTaxSnapshot
from celerp.services.currencies import CURRENCY_CODES
from ui.i18n import t
from ui.components.encode import html_response
from celerp.agent_markers import agent_excluded

# Authenticated router — share token generation requires login
router = APIRouter(dependencies=[Depends(get_current_user)])

# Public router — share token lookup and recipient import require no auth
public_router = APIRouter()

_TOKEN_BYTES = 9  # 72-bit URL-safe token (12 chars) — short enough to share by hand, unguessable, revocable
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# A bundle arrives from another party — treat it as untrusted input. Cap what we
# read, accept only known fields, and recompute all money locally rather than
# trusting the sender's numbers.
_MAX_BUNDLE_BYTES = 1_000_000
_MAX_LINE_ITEMS = 1000
_MAX_STR = 2000
_MAX_NOTES = 20_000
_FETCH_TIMEOUT = 10.0

_DOC_STR_FIELDS = frozenset({
    "doc_type", "list_type", "ref_id", "doc_number", "reference", "issue_date", "due_date", "valid_until",
    "expected_delivery", "currency", "company_name", "company_address", "company_phone",
    "company_tax_id", "company_email", "company_website", "contact_name", "contact_company_name",
    "contact_email", "contact_phone", "contact_billing_address", "contact_shipping_address",
    "contact_tax_id", "contact_billing_attn", "shipping_attn", "terms", "terms_template", "terms_text",
    "customer_note", "payment_terms", "discount_type", "carrier", "tracking",
})
_DOC_NUM_FIELDS = frozenset({
    "discount", "shipping", "subtotal", "tax", "tax_rate", "total", "stated_paid",
})
_LINE_STR_FIELDS = frozenset({
    "sku", "name", "description", "unit", "sell_by", "weight_unit",
    "hs_code", "country_of_origin", "tax_code",
})
_LINE_NUM_FIELDS = frozenset({
    "quantity", "unit_price", "pieces", "weight", "tax_rate", "discount_pct",
})


def _import_link(link: str | None, src: str | None, token: str | None) -> str:
    """One share link from either input form: ``link``, or the older
    ``src`` + ``token`` pair. Mixed or incomplete input is rejected."""
    if link:
        if src or token:
            raise HTTPException(status_code=400, detail=t("documents.err_give_either_link_src_token_not"))
        return link
    if not (src and token):
        raise HTTPException(status_code=400, detail=t("documents.err_share_link_required"))
    if not _TOKEN_RE.fullmatch(token):
        raise HTTPException(status_code=400, detail=t("docs_import.invalid_share_link"))
    return f"{src.rstrip('/')}/share/{token}"


# ---------------------------------------------------------------------------
# Untrusted-input guards (SSRF, size caps, field whitelist + money recompute)
# ---------------------------------------------------------------------------

async def _validate_share_link(link: str) -> str:
    """Return the share page URL for a public share link, or 400.

    Every Celerp share link is a public page whose last path segment is its
    token, with the bundle download at ``<page>/bundle``."""
    try:
        page = await validate_public_base_url(link, reject_query=True, reject_fragment=True)
    except Refused as exc:
        raise HTTPException(status_code=400, detail=refusal_detail(exc)) from exc
    token = urlsplit(page).path.rsplit("/", 1)[-1]
    if not token:
        raise HTTPException(status_code=400, detail=t("docs_import.invalid_share_link"))
    return page


async def _read_body_capped(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail=t("documents.err_share_too_large"))
    return bytes(body)


def _num(v) -> float:
    """A bundle number; one that is not finite or is past the money limit (within_money_limit)
    is refused, so no figure of a shared document reaches a computation it cannot be held in."""
    try:
        f = to_float(v)
    except (TypeError, ValueError):
        return 0.0
    if not within_money_limit(to_decimal(f)):
        raise HTTPException(status_code=422, detail=t("documents.err_share_bad_number"))
    return f


def _str(v, limit: int = _MAX_STR) -> str | None:
    if v is None:
        return None
    return str(v)[:limit]


def _sanitize_taxes(raw) -> list[LineTaxSnapshot]:
    """The bundle's taxes as tax definitions, amounts left to be recomputed. A tax entry that
    cannot be read is refused by name, never dropped from the totals; only its sender can
    correct it."""
    named = unreadable_tax(raw)
    if named is not None:
        raise HTTPException(status_code=422, detail=t("documents.err_tax_unreadable_shared", tax=named))
    out: list[LineTaxSnapshot] = []
    for tax in (raw or [])[:20]:
        out.append(LineTaxSnapshot(
            code=str(tax.get("code") or "")[:64],
            rate=_num(tax.get("rate")),
            amount=0.0,  # recomputed below — never trust the sender's amount
            order=int(_num(tax.get("order"))),
            is_compound=bool(tax.get("is_compound")),
            label=str(tax.get("label") or "")[:64],
            base_fraction=tax.get("base_fraction"),
        ))
    return out


def _public_tax(tax) -> dict | str:
    """One tax a bundle carries. A number that is not finite is refused as such (_num) before
    anything else; an entry that is not a tax a total can be computed from (computable_tax)
    leaves as its text (tax_text), so the recipient is told about it rather than given totals
    without it or at another rate."""
    if not isinstance(tax, dict):
        return tax_text(tax)
    rate, amount, order = _num(tax.get("rate")), _num(tax.get("amount")), _num(tax.get("order"))
    if not computable_tax(tax):
        return tax_text(tax)
    share = {} if tax.get("base_fraction") is None else {"base_fraction": float(tax["base_fraction"])}
    return {
        "code": str(tax.get("code") or "")[:64],
        "rate": rate,
        "amount": amount,
        "order": int(order),
        "is_compound": bool(tax.get("is_compound")),
        "label": str(tax.get("label") or "")[:64],
        **share,
    }


def _public_taxes(raw) -> list:
    """The taxes a bundle carries (_public_tax)."""
    if raw is None:
        return []
    return [_public_tax(tax) for tax in (raw if isinstance(raw, list) else [raw])[:20]]


_TAX_LISTS = ("doc_taxes", "shipping_taxes")


def _public_bundle_doc(doc: dict) -> dict:
    """Allowlisted customer-facing bundle state; internal projection fields never leave the sender."""
    if not isinstance(doc, dict):
        raise HTTPException(status_code=422, detail=t("documents.err_share_damaged"))
    out: dict = {}
    for key in _DOC_STR_FIELDS:
        value = _str(
            doc.get(key),
            _MAX_NOTES if key in {"terms", "terms_text", "customer_note"} else _MAX_STR,
        )
        if value is not None:
            out[key] = value
    # Bundles may originate from pre-terms_text installations. Keep accepting
    # the historical alias, but publish/import one canonical customer-facing
    # field. An explicit canonical blank deliberately suppresses legacy text.
    if "terms_text" not in out and "terms" in out:
        out["terms_text"] = out["terms"]
    out.pop("terms", None)
    for key in _DOC_NUM_FIELDS:
        if key in doc:
            out[key] = _num(doc.get(key))

    raw_lines = doc.get("line_items")
    if not isinstance(raw_lines, list):
        raw_lines = []
    if len(raw_lines) > _MAX_LINE_ITEMS:
        raise HTTPException(status_code=422, detail=t("documents.err_share_too_many_lines"))
    lines: list[dict] = []
    for raw in raw_lines:
        if not isinstance(raw, dict):
            continue
        line: dict = {}
        for key in _LINE_STR_FIELDS:
            value = _str(raw.get(key), _MAX_STR)
            if value is not None:
                line[key] = value
        for key in _LINE_NUM_FIELDS | {"line_total"}:
            if key in raw:
                line[key] = _num(raw.get(key))
        taxes = _public_taxes(raw.get("taxes"))
        if taxes:
            line["taxes"] = taxes
        elif line_tax_unset(raw):
            line["taxes"] = None
        lines.append(line)
    out["line_items"] = lines

    for key in _TAX_LISTS:
        taxes = _public_taxes(doc.get(key))
        if taxes:
            out[key] = taxes
    return out


def _refuse_code_claims(doc: dict) -> None:
    """Refuse (documents.err_tax_needs_code) a bundle tax, on a line, the shipping or the document,
    that sets a field only a company tax code decides (code_claims), whether or not it names a
    code id: a sender's code id is never one of this company's, so a shared tax is its name and
    rate, and a claim the allowlist would drop is refused rather than ignored."""
    for value in doc_tax_lists(doc):
        for tax in value if isinstance(value, list) else [value]:
            if isinstance(tax, dict) and code_claims(tax):
                raise HTTPException(status_code=422, detail=catalog_refusal(
                    "documents.err_tax_needs_code", name=tax_text(tax)))


def _sanitize_bundle_doc(doc: dict, *, stated_nets: bool = False) -> dict:
    """Rebuild a doc from an allowlist and recompute every monetary value locally.

    Nothing from the sender's bundle is trusted for money or status: line totals
    are derived here from quantity × price, and the discount, taxes and totals
    from the same calculation every document uses, so a tampered bundle can
    never misstate the figures the recipient sees; a tax claiming what only a
    company tax code decides is refused (_refuse_code_claims). ``stated_nets`` takes each
    line's amount as the line states it instead (an e-invoice's BT-131, which
    en16931.check has already bound), so the one calculation runs on them.
    """
    if not isinstance(doc, dict):
        raise HTTPException(status_code=422, detail=t("documents.err_share_damaged"))
    doc_type = str(doc.get("doc_type") or "").strip()
    if doc_type not in SHAREABLE_DOC_TYPES:
        raise HTTPException(status_code=422, detail=t("documents.err_share_type_unsupported"))

    _refuse_code_claims(doc)
    public = _public_bundle_doc(doc)
    currency = public.get("currency")
    if currency not in CURRENCY_CODES:
        raise HTTPException(status_code=422, detail=t("documents.err_share_currency"))
    # Payment state and derived totals are local accounting facts. Never
    # accept them from an untrusted sender: totals are recomputed below, and a
    # received document carries no payment state at all.
    derived = {"line_items", "doc_taxes", "shipping_taxes", "subtotal", "tax", "total", "amount_paid", "amount_outstanding"}
    out: dict = {k: v for k, v in public.items() if k not in derived}
    out["currency"] = currency
    out["discount_type"] = public.get("discount_type") or "flat"
    if out["discount_type"] not in ("flat", "percentage"):
        raise HTTPException(status_code=422, detail=t("documents.err_share_discount"))
    out["discount"] = _num(public.get("discount"))
    out["shipping"] = _num(public.get("shipping"))

    lines: list[dict] = []
    for raw in public.get("line_items") or []:
        line: dict = {k: v for k, v in raw.items() if k in _LINE_STR_FIELDS or k in _LINE_NUM_FIELDS}
        line["line_total"] = to_stored_float(document_line_amount(raw if stated_nets else line, currency) or to_decimal(0),
                                             what="received.th_line_total")
        taxes = _sanitize_taxes(raw.get("taxes"))
        if taxes:
            line["taxes"] = [t.model_dump() for t in taxes]
        elif line_tax_unset(raw):
            line["taxes"] = None
        lines.append(line)
    out["line_items"] = lines

    # The sender's tax figure is read only as a legacy input: with no rate to
    # recompute it from, the document is refused rather than imported with a
    # different amount.
    inputs = {**out, "tax": _num(public.get("tax"))}
    for key in _TAX_LISTS:
        taxes = _sanitize_taxes(public.get(key))
        if taxes:
            inputs[key] = [t.model_dump() for t in taxes]
    try:
        out.update(document_money(inputs, lines, currency, keep_unrated_tax=False))
    except UnratedTaxError as exc:
        raise HTTPException(
            status_code=422,
            detail=t("documents.err_share_tax_no_rate"),
        ) from exc
    return out


# ---------------------------------------------------------------------------
# Authenticated endpoints
# ---------------------------------------------------------------------------

def _share_active(row: DocShareToken) -> bool:
    """A link resolves while it is not revoked and not past its expiry instant.
    The rule lives once in celerp.models.share; this is its module-side name."""
    return share_is_active(row)


async def _find_share_row(session: AsyncSession, company_id, entity_id: str) -> DocShareToken | None:
    return (await session.execute(
        select(DocShareToken).where(
            DocShareToken.company_id == company_id,
            DocShareToken.entity_id == entity_id,
        ).execution_options(populate_existing=True)
    )).scalar_one_or_none()


async def _share_row_to_change(session: AsyncSession, company_id, entity_id: str) -> DocShareToken | None:
    """The document's share link, read under the company lock as the previous holder
    left it, so two requests never mint two links or overwrite each other's change."""
    await lock_company(session, company_id)
    return await _find_share_row(session, company_id, entity_id)


async def _active_share_row(session: AsyncSession, token: str) -> DocShareToken | None:
    """Resolve a public token to its row; expired links are treated as revoked."""
    row = (await session.execute(
        select(DocShareToken).where(DocShareToken.token == token)
    )).scalar_one_or_none()
    return row if row is not None and _share_active(row) else None


async def get_or_create_share_token(session: AsyncSession, company_id, entity_id: str) -> DocShareToken:
    """Return the entity's share token row, minting a deactivated one if none
    exists. A document's link is stable for its lifetime: activation (Share),
    deactivation (Revoke) and expiry toggle the same token. Caller commits."""
    row = await _share_row_to_change(session, company_id, entity_id)
    if row is None:
        row = DocShareToken(
            company_id=company_id, entity_id=entity_id,
            token=secrets.token_urlsafe(_TOKEN_BYTES),
            revoked_at=datetime.now(timezone.utc),  # born deactivated; Share turns it on
        )
        session.add(row)
    return row


async def public_view_url(token: str) -> str | None:
    """Direct link to the branded read-only view, or None when no link can be
    minted. A paid instance builds `<public_url>/share/<token>`; a free
    relay-bound instance mints a `share.celerp.com` envelope through the relay
    seam; a self-hosted instance (no relay) returns None."""
    base = (settings.celerp_public_url or "").rstrip("/")
    if base:
        return f"{base}/share/{token}"
    from celerp.services import relay_share
    return await relay_share.mint_free_share_url(token)


# Emailing a document always shares it for this long, so the recipient's view
# link is guaranteed to work without the sender managing expiry by hand.
SEND_SHARE_DAYS = 30


async def send_view_url(session: AsyncSession, company_id, entity_id: str) -> str | None:
    """Activate the public share link for a send and return its URL, or None
    when no link can be minted (a self-hosted instance with no relay).

    Sending IS the share: the link is reactivated and given a fresh
    SEND_SHARE_DAYS window each time, so every emailed link is live. A free
    relay-bound instance brings its lazy tunnel up so the link resolves once
    sent. Caller commits."""
    row = await get_or_create_share_token(session, company_id, entity_id)
    row.revoked_at = None
    row.expires_at = datetime.now(timezone.utc) + timedelta(days=SEND_SHARE_DAYS)
    from celerp.services import relay_share
    relay_share.ensure_running()
    return await public_view_url(row.token)


async def send_pay_url(session: AsyncSession, company_id, entity_id: str) -> str | None:
    """Online-payment link for a send email, when cloud-connected and Stripe is
    connected. Rides the same stable share token the view link activates (call
    send_view_url first in a send flow), so both links live and die together.
    Caller commits."""
    from celerp.services import payments as _pay
    base = (settings.celerp_public_url or "").rstrip("/")
    if not base or not _pay.payments_enabled():
        return None
    row = await get_or_create_share_token(session, company_id, entity_id)
    return f"{base}/pay/{row.token}"


async def share_import_url(session: AsyncSession, row: DocShareToken | None,
                           view_url: str | None = None) -> str | None:
    """Import link for a live share of an importable document: the accept page
    carrying the public view address. None otherwise, so a printed or saved
    copy never carries a link that goes nowhere."""
    if row is None or not _share_active(row):
        return None
    doc = await session.get(Projection, (row.company_id, row.entity_id))
    if doc is None or not is_shareable(doc.entity_type, doc.state or {}):
        return None
    view_url = view_url or await public_view_url(row.token)
    return import_accept_url(view_url) if view_url else None


def _shareable(row: Projection | None) -> None:
    """Refuse a share of anything but a shareable document or list."""
    if row is None or row.entity_type not in ("doc", "list"):
        raise HTTPException(status_code=404, detail=t("documents.document_not_found"))
    if not is_shareable(row.entity_type, row.state or {}):
        raise HTTPException(status_code=422, detail=t("documents.err_share_type_not_shareable"))


async def _share_status(session: AsyncSession, row: DocShareToken | None) -> dict:
    """Uniform share-state payload for the UI: status/create/revoke all return it."""
    if row is None:
        return {"shared": False, "active": False, "revoked": False, "expired": False,
                "token": None, "url": None, "view_url": None, "expires_at": None}
    active = _share_active(row)
    view_url = await public_view_url(row.token)
    return {
        "shared": active,
        "active": active,
        "revoked": row.revoked_at is not None,
        "expired": row.revoked_at is None and not active,
        "token": row.token,
        "url": await share_import_url(session, row, view_url),
        "view_url": view_url,
        "expires_at": row.expires_at.date().isoformat() if row.expires_at else None,
    }


class ShareCreateBody(BaseModel):
    # ISO date (YYYY-MM-DD); the link stops resolving at the end of that day UTC.
    # None/empty = no expiry.
    expires_at: str | None = None


@router.get("/docs/{entity_id}/share/state", dependencies=[require_permission("view_documents")], openapi_extra={"x-celerp-agent": True}, summary="Show whether a document or list has a working share link.")
async def share_state(
    entity_id: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Read-only share state for the page-load status light. Never mints a
    token (so merely viewing a document doesn't create share rows)."""
    row = await _find_share_row(session, company_id, entity_id)
    return {"active": bool(row is not None and _share_active(row))}


@router.get("/docs/{entity_id}/share", openapi_extra={"x-celerp-agent": True}, summary="Read the share link of a document or list with its expiry.")
async def share_status(
    entity_id: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Share panel state for a document or list, with its link. Mints the
    (deactivated) token on first call so the panel always shows the document's
    stable URL; never activates anything. The link is a credential, so this needs
    the permission sharing does; the status light reads /share/state."""
    _shareable(await session.get(Projection, (company_id, entity_id)))
    share_row = await get_or_create_share_token(session, company_id, entity_id)
    await session.commit()
    return await _share_status(session, share_row)


@router.post("/docs/{entity_id}/share", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Create a share link for a document or list, or change its expiry.")
async def create_share_link(
    entity_id: str,
    body: ShareCreateBody | None = None,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create the public share token for a document or list (or update the
    expiry of the existing one)."""
    expires = None
    if body and body.expires_at:
        try:
            expiry_date = _date.fromisoformat(body.expires_at)
        except ValueError:
            raise HTTPException(status_code=422, detail=t("documents.err_share_expiry_format"))
        expires = datetime.combine(expiry_date, _time(23, 59, 59), tzinfo=timezone.utc)
        if expires <= datetime.now(timezone.utc):
            raise HTTPException(status_code=422, detail=t("documents.err_share_expiry_past"))

    # Judged under the company lock, so a void that lands first is the state it sees.
    await lock_company(session, company_id)
    _shareable(await session.get(Projection, (company_id, entity_id), populate_existing=True))
    share_row = await get_or_create_share_token(session, company_id, entity_id)
    share_row.revoked_at = None
    share_row.expires_at = expires
    # A free instance's tunnel is lazy: creating a share brings it up on demand
    # so the link resolves. A no-op for a paid (always-on) or self-hosted instance.
    from celerp.services import relay_share
    relay_share.ensure_running()
    await session.commit()
    return await _share_status(session, share_row)


@router.delete("/docs/{entity_id}/share", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Turn off the share link of a document or list so it stops working.")
async def revoke_share_link(
    entity_id: str,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Deactivate the share link immediately. The token row persists so the
    document keeps its stable URL; Share turns the same link back on."""
    token_row = await _share_row_to_change(session, company_id, entity_id)
    if not token_row:
        raise HTTPException(status_code=404, detail=t("documents.err_share_none"))
    token_row.revoked_at = datetime.now(timezone.utc)
    await session.commit()
    return await _share_status(session, token_row)


# ---------------------------------------------------------------------------
# Public endpoints (no auth)
# ---------------------------------------------------------------------------

async def _letterhead(session: AsyncSession, company_id, issue_date=None) -> dict:
    """Company letterhead fields for the shared document - the DB-side mirror
    of the UI's resolution: the company's self-contact first, company
    settings as the fallback."""
    from celerp.models.company import Company
    company = await session.get(Company, company_id)
    if company is None:
        return {}
    cfg = company.settings or {}
    contact_state: dict = {}
    self_id = cfg.get("self_contact_id")
    if self_id:
        crow = await session.get(Projection, (company_id, self_id))
        if crow is not None and crow.entity_type == "contact":
            contact_state = crow.state or {}
    prepared = prepare_document_output(
        {"issue_date": issue_date}, company={"name": company.name, "settings": cfg}, self_contact=contact_state,
    )
    return letterhead_fields(prepared)


async def _resolve_share_contact(session: AsyncSession, company_id, state: dict) -> None:
    """Fill the Bill-To block from the contact projection when the doc state
    only carries a contact_id, and the document language from the contact and
    the company settings."""
    from celerp.services.account_roles import current_settings
    cid = state.get("contact_id")
    crow = await session.get(Projection, (company_id, cid)) if cid else None
    contact = (crow.state or {}) if crow is not None and crow.entity_type == "contact" else {}
    settings = await current_settings(session, company_id)
    state.update(prepare_document_output(state, company={"settings": settings}, contact=contact))


async def _enrich_share_lines(session: AsyncSession, company_id, state: dict) -> str:
    """Source pieces/weight (and the weight's unit) from each line's item for
    the shared view - the DB-side mirror of the UI print enrichment. It also
    backfills HS code / country of origin from the item, and an issued one reads each
    item as it was at Issue (shipping.issued_item); shipping documents add the gross
    weight. When the
    company shows barcodes on lines, every doc type backfills barcodes onto
    lines saved before barcode stamping.

    Returns the company's line_item_identifier mode (it loads Company anyway),
    so the caller can pass it to the renderer without a second lookup."""
    from celerp.models.company import Company
    from celerp.services.line_measures import (
        LINE_IDENTIFIER_MODES, identifier_backfill, item_measure_meta, resolve_line_measures)
    from celerp.services.shipping import (
        SHIPPING_LIST_TYPE, backfill_item_customs, issued_item, line_gross_weight)
    from celerp.services.units import DEFAULT_UNITS, build_unit_map
    company = await session.get(Company, company_id)
    settings = (company.settings or {}) if company else {}
    ident_mode = settings.get("line_item_identifier")
    if ident_mode not in LINE_IDENTIFIER_MODES:
        ident_mode = "sku"
    invoice_layout = state.get("doc_type") in INVOICE_LAYOUT_DOC_TYPES
    if not invoice_layout and ident_mode == "sku":
        return ident_mode
    units = settings.get("units") or DEFAULT_UNITS
    umap = build_unit_map(units)
    is_shipping = state.get("list_type") == SHIPPING_LIST_TYPE
    for li in state.get("line_items") or []:
        eid = li.get("entity_id") or li.get("item_id")
        if not eid:
            continue
        item = issued_item(li, state)
        if item is None:
            irow = await session.get(Projection, (company_id, eid))
            if irow is None or irow.entity_type != "item":
                continue
            item = irow.state or {}
        if ident_mode != "sku":
            identifier_backfill(li, item)
        if not invoice_layout:
            continue
        meta = item_measure_meta(item, umap)
        li["pieces"], li["weight"], li["weight_unit"], _, qty_is_weight = resolve_line_measures(
            li, unit_map=umap, item_meta=meta)
        backfill_item_customs(li, item, state)
        if is_shipping:
            li["gross_weight"], li["gross_weight_unit"] = line_gross_weight(li, item, qty_is_weight)
    return ident_mode


@public_router.get("/share/{token}", openapi_extra=agent_excluded("public"))
async def view_shared_doc(
    token: str,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Public read-only document view - the exact letterhead layout the Print
    button produces, plus the shared quiet footer. No authentication required.
    CORS: Access-Control-Allow-Origin: * so celerp.com/accept JS can probe reachability.
    """
    share_row = await _active_share_row(session, token)
    if share_row is None:
        return html_response(_not_found_page("link-expired"), status_code=404)

    row = await session.get(Projection, (share_row.company_id, share_row.entity_id))
    if row is None:
        return html_response(_not_found_page("doc-missing"), status_code=404)

    state = dict(row.state or {})
    if row.entity_type == "list":
        state.setdefault("doc_type", "list")
        if not state.get("issue_date"):
            state["issue_date"] = state.get("created_at") or state.get("date")
    for key, value in (await _letterhead(session, share_row.company_id, state.get("issue_date"))).items():
        if key not in state and value:
            state[key] = value
    await _resolve_share_contact(session, share_row.company_id, state)
    ident_mode = await _enrich_share_lines(session, share_row.company_id, state)

    importable = is_shareable(row.entity_type, state)
    # The page points its Import link at the address it is read from, which
    # behind share.celerp.com only the browser knows.
    base = (settings.celerp_public_url or "").rstrip("/")
    import_url = (import_accept_url(f"{base}/share/{token}") if base else IMPORT_ACCEPT_URL) if importable else None
    # Online payment: offered on money-carrying, payable doc types when this
    # instance has Stripe connected. The renderer drops the bar once nothing
    # is outstanding, so a paid invoice's link quietly reverts to view-only.
    pay_url = None
    from celerp.services import payments as _pay
    if _pay.payments_enabled() and state.get("doc_type") in ("invoice", "proforma"):
        pay_url = f"/pay/{token}"
    html = render_doc_print_html(
        state,
        import_url=import_url,
        import_from_page=True,
        pay_url=pay_url,
        line_identifier=ident_mode,
    )
    return html_response(html, headers={"Access-Control-Allow-Origin": "*"})


@public_router.options("/share/{token}", openapi_extra=agent_excluded("public"))
async def share_cors_preflight(token: str) -> Response:
    """Handle CORS preflight for the share endpoint."""
    return Response(
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        }
    )


async def _document_revision(session: AsyncSession, row: Projection) -> int:
    """This document's own revision number: how many events it had when the
    projection that supplies the exported content was written. Counting only
    up to that projection's version keeps the number and the content from the
    same moment, even when a newer event lands while the bundle is built. It
    only grows, and says nothing about activity elsewhere in the books."""
    return (await session.execute(
        select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.company_id == row.company_id,
            LedgerEntry.entity_id == row.entity_id,
            LedgerEntry.id <= row.version,
        )
    )).scalar_one()


@public_router.get("/share/{token}/bundle", openapi_extra=agent_excluded("public"))
async def download_share_bundle(
    token: str,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Download the document as a .celerp JSON bundle (fallback for p2p import failures)."""
    share_row = await _active_share_row(session, token)
    if share_row is None:
        raise HTTPException(status_code=404, detail=t("documents.err_share_link_off"))

    row = await session.get(Projection, (share_row.company_id, share_row.entity_id))
    if row is None:
        raise HTTPException(status_code=404, detail=t("documents.err_share_doc_deleted"))

    doc = dict(row.state or {})
    if row.entity_type == "list":
        doc.setdefault("doc_type", share_doc_type(row.entity_type, doc))
    for key, value in (await _letterhead(session, share_row.company_id)).items():
        if key not in doc and value:
            doc[key] = value
    if not doc.get("currency"):
        # A document without its own currency is in the company currency,
        # the same default it would be given when created today.
        from celerp.models.company import Company
        company = await session.get(Company, share_row.company_id)
        doc["currency"] = ((company.settings or {}) if company else {}).get("currency", "USD")
    await _resolve_share_contact(session, share_row.company_id, doc)
    public_doc = _public_bundle_doc(doc)
    ref = public_doc.get("ref_id") or public_doc.get("doc_number") or share_row.entity_id
    from celerp.config import ensure_instance_id
    bundle = {
        "version": 1,
        "doc": public_doc,
        # Stable identity of this document, whichever link or file carries it:
        # the recipient files every revision of it under one Received entry.
        # The company is named by a digest of the installation and company ids,
        # stable for the recipient without revealing either id.
        "source": {
            "installation": hashlib.sha256(ensure_instance_id().encode()).hexdigest(),
            "company": hashlib.sha256(f"{ensure_instance_id()}\n{share_row.company_id}".encode()).hexdigest(),
            "document": share_row.entity_id,
            "revision": await _document_revision(session, row),
        },
        "exported_at": datetime.now(timezone.utc).isoformat(),
    }
    filename = f"{ref}.celerp"
    return Response(
        content=json.dumps(bundle, default=str),
        media_type="application/json",
        headers={
            "Content-Disposition": content_disposition("attachment", filename),
            "Access-Control-Allow-Origin": "*",
        },
    )


@public_router.post("/docs/import-link", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Fetch a document another Celerp company shared by link and file it under Received.")
async def import_shared_doc(
    link: str | None = Query(None, description="The share link: the page the sender's document is shown on"),
    src: str | None = Query(None, description="Older link form: the sender's public address, given with token"),
    token: str | None = Query(None, description="Older link form: the share token, given with src"),
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Fetch a document another Celerp shared and file it in Received.

    Nothing is booked: the recipient reviews it there and books it explicitly.
    """
    page = await _validate_share_link(_import_link(link, src, token))
    fetch_url = f"{page}/bundle"

    try:
        from celerp.services.outbound_url import (
            PublicFetchTooLarge,
            fetch_public_bytes,
        )

        r = await fetch_public_bytes(
            fetch_url,
            max_bytes=_MAX_BUNDLE_BYTES,
            timeout=_FETCH_TIMEOUT,
        )
        if r.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail=t("documents.err_share_sender_unknown"),
            )
        if r.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=t("documents.err_share_sender_error", status=r.status_code),
            )
        bundle = json.loads(r.content)
    except PublicFetchTooLarge as exc:
        raise HTTPException(status_code=413, detail=t("documents.err_share_too_large")) from exc
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail=t("documents.err_share_sender_offline"))

    return await _import_bundle(bundle, company_id, user.id, session, page)


@public_router.post("/docs/import-bundle", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs"}, summary="Import a Celerp document file someone sent and file it under Received.")
async def import_bundle_upload(
    request: Request,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Accept a .celerp bundle (JSON body or multipart file) and import as received doc.

    Used when p2p fetch is unavailable (sender on private network).
    Accepts: application/json body OR multipart/form-data with field 'bundle'.
    """
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > 2 * _MAX_BUNDLE_BYTES:
        raise HTTPException(status_code=413, detail=t("documents.err_share_too_large"))

    await end_before_waiting(session, "a document file is read")  # nothing held while the client sends
    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type:
        async with request.form() as form:
            file = form.get("bundle")
            if file is None:
                raise HTTPException(status_code=422, detail=t("documents.err_share_no_file"))
            raw = await file.read(_MAX_BUNDLE_BYTES + 1)
        if len(raw) > _MAX_BUNDLE_BYTES:
            raise HTTPException(status_code=413, detail=t("documents.err_share_too_large"))
        try:
            bundle = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=422, detail=t("documents.err_share_not_bundle"))
    else:
        raw = await _read_body_capped(request, _MAX_BUNDLE_BYTES)
        try:
            bundle = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=422, detail=t("documents.err_request_body_not_valid_json"))

    return await _import_bundle(bundle, company_id, user.id, session, None)


def _purchase_codes(document: dict, company_settings: dict) -> None:
    """Give each received tax, on a line, the shipping or the document (doc_tax_lists), the
    company's one purchase tax code that charges the same tax on the issue date: the same rate,
    a 0% rate too, under the VAT category the file states, on the same share of the amount
    (matching_tax, en16931.categories_of), so the bill books under that code. A tax no purchase
    code charges that way, or several do, keeps the supplier's category as its code and no code
    id, for the user to pick one: VAT the supplier charged is never booked under a reverse charge
    code at the same rate, nor a tax on part of the shipping under a code on all of it."""
    from celerp.exchange.en16931 import categories_of
    from celerp.localization.taxcodes import tax_share
    from celerp.tax_regimes import line_tax, matching_tax, side_taxes, tax_day, taxes_for

    day = tax_day(document, company_settings.get("timezone"))
    codes = taxes_for(side_taxes(company_settings, "bill"), "bill")
    for taxes in doc_tax_lists(document):
        for i, tax in enumerate(taxes if isinstance(taxes, list) else []):
            if not isinstance(tax, dict):
                continue
            match = matching_tax(codes, "", float(tax.get("rate") or 0), day,
                                 categories_of(str(tax.get("code") or "")), tax_share(tax.get("base_fraction")))
            if match is not None:
                taxes[i] = line_tax(match, day, "purchase")


def einvoice_document(invoice, company_settings: dict) -> dict:
    """The document a received e-invoice files as: its terms checked (en16931.check), then the
    shared-bundle allowlist and money computed once from the net each line states (BT-131,
    already bound by the check), so the bill owes what the supplier asks; a shared bundle's lines
    are recomputed, an e-invoice's are not. The recompute is held to the file within the check's
    tolerance; then each rate takes the tax the file states, each line tax the company's purchase
    code (_purchase_codes), and the money is computed as the booking computes it. The document
    returned is held to the file exactly (check_recomputed booked). Raises en16931.Unreadable
    naming the term a file fails."""
    from celerp.exchange import en16931

    en16931.check(invoice)
    document = _sanitize_bundle_doc(en16931.to_document(invoice), stated_nets=True)
    en16931.check_recomputed(invoice, document)
    document[STATED_TAXES_FIELD] = stated_tax_groups(document, en16931.stated_tax(invoice))
    _purchase_codes(document, company_settings)
    document.update(document_money(document, document["line_items"], invoice.currency, keep_unrated_tax=False))
    en16931.check_recomputed(invoice, document, booked=True)
    return document


@public_router.post("/docs/import-einvoice", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/docs/received"}, summary="Import an e-invoice file a supplier sent (UBL or CII) and file it under Received.")
async def import_einvoice(
    request: Request,
    company_id: _uuid.UUID = Depends(get_current_company_id),
    _: None = require_permission("edit_documents"),
    user=Depends(get_current_user),
    company_settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """File a received EN 16931 e-invoice (multipart field ``file``) under Received with the
    file kept as its original. Its terms are checked (en16931.check) and its money recomputed
    locally; a file that fails is refused naming the term, and nothing is filed."""
    from celerp.exchange import en16931, read
    from celerp.services.attachments import storing

    async with request.form(max_files=1) as form:
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            raise HTTPException(status_code=422, detail=t("documents.err_share_no_file"))
        raw = await upload.read(en16931.MAX_BYTES + 1)
        filename = (upload.filename or "e-invoice.xml")[:_MAX_STR]
    try:
        invoice = read(raw)
        document = einvoice_document(invoice, company_settings)
    except en16931.Unreadable as exc:
        raise HTTPException(status_code=422, detail=catalog_refusal("exchange.err_unreadable", reason=exc.refusal))
    # Checked as the document it books as (a bill, or a supplier credit note): refused here, with
    # nothing kept, when that could not post.
    refuse_negative_taxes({**document, "doc_type": received.BOOK_TARGETS[document["doc_type"]].type})
    seller = invoice.seller
    bundle = {"source": {"installation": received.EINVOICE_INSTALLATION, "company": seller.tax_id or seller.name,
                         "document": invoice.number}}
    async with storing(session, company_id) as store:
        # Stored as plain text: the bytes are kept exactly, and never served as markup.
        meta = await store.file(raw, filename, "text/plain")
        rid = await received.record_received(session, company_id, user.id, bundle=bundle, document=document,
                                             link=None, original=meta)
        row = await session.get(Projection, (company_id, rid), populate_existing=True)
        kept = (row.state or {}).get("original") or {}
        if kept.get("id") != meta["id"]:
            await store.discard(meta)
    return Response(status_code=302, headers={"Location": f"/docs/received/{rid}"})


# ---------------------------------------------------------------------------
# Shared import helper
# ---------------------------------------------------------------------------

async def _import_bundle(
    bundle: dict,
    company_id: _uuid.UUID,
    actor_id: _uuid.UUID,
    session: AsyncSession,
    link: str | None,
) -> Response:
    """File a .celerp bundle in Received. Returns a redirect to the Received entry. A bundle
    whose source names the e-invoice installation is refused: it would land on, and revise, a
    received e-invoice with a document no e-invoice check has passed."""
    if not isinstance(bundle, dict):
        raise HTTPException(status_code=422, detail=t("documents.err_share_damaged"))
    if received.source_identity(bundle, link, "").installation == received.EINVOICE_INSTALLATION:
        raise HTTPException(status_code=422, detail=catalog_refusal("documents.err_share_einvoice_source"))
    doc = bundle.get("doc") or {}
    if not isinstance(doc, dict) or not doc:
        raise HTTPException(status_code=422, detail=t("documents.err_share_empty"))

    # Accept only known fields and recompute money locally — never trust the bundle.
    document = _sanitize_bundle_doc(doc)
    rid = await received.record_received(
        session, company_id, actor_id, bundle=bundle, document=document, link=link,
    )
    await session.commit()

    return Response(
        status_code=302,
        headers={"Location": f"/docs/received/{rid}"},
    )
