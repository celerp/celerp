# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

import uuid
from collections.abc import Sequence

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from celerp.events.engine import emit_event, find_event_by_idempotency
from celerp.importers.results import ImportOutcome, failure_reason, record_refused, row_refusal
from celerp.models.projections import Projection
from celerp.accounting_roles import catalog_refusal
from celerp.services.currencies import require_currency_code, require_email, require_phone
from celerp.services.peer_import import SourceRevision

CONTACT_CREATED = "crm.contact.created"
CONTACT_WRITE_FIELDS = frozenset({
    "name", "company_name", "website", "email", "phone", "currency",
    "billing_address", "shipping_address", "tax_id", "contact_type",
    "price_list", "payment_terms", "credit_limit", "attributes", "tags",
})


def require_contact_write_fields(values: dict) -> None:
    if set(values) - CONTACT_WRITE_FIELDS:
        raise HTTPException(status_code=422, detail=catalog_refusal("label.not_editable"))


_NULLABLE_CONTACT_FIELDS = frozenset({
    "company_name", "email", "phone", "billing_address", "shipping_address", "currency",
})


class CRMImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None
    source_revision: SourceRevision = None  # a connected company's records only


def require_contact_fields(values: dict, current: dict | None = None) -> None:
    """Refuse (422) a contact write breaking the rules every contact keeps, whichever door
    it comes through: a name that is not blank, a supported currency, a phone with enough
    digits and one email address. ``values`` are the fields the write sets; ``current`` is
    the contact as it stands, None for a new one. A currency the contact already holds is
    kept even where ISO 4217 has since withdrawn it."""
    if (current is None or "name" in values) and not str(values.get("name") or "").strip():
        raise HTTPException(status_code=422, detail=catalog_refusal("contacts.err_name_required"))
    if values.get("currency") != (current or {}).get("currency"):
        require_currency_code(values.get("currency"))
    require_phone(values.get("phone"))
    require_email(values.get("email"))


def contact_import_identity(data: dict) -> str:
    """The contact an import row stands for: its email, else its phone, else its name,
    compared case-insensitively. Empty when the row carries none of them."""
    for key in ("email", "phone", "name"):
        value = str(data.get(key) or "").strip()
        if value:
            return value.lower()
    return ""


def _live(state: dict) -> bool:
    return not state.get("deleted") and not state.get("merged_into")


def _imported_type(current: str | None, imported: str) -> str:
    """A customer imported again as a vendor (or the reverse) is both: an import adds a
    role to a contact, never takes away one its documents rely on."""
    if current in ("customer", "vendor", "both") and imported in ("customer", "vendor") and current != imported:
        return "both"
    return imported


async def import_contact_records(
    session,
    company_id,
    actor_id,
    records: Sequence[CRMImportRecord],
    *,
    match_identity: bool,
    allow_null_updates: bool = False,
) -> ImportOutcome:
    """Create each imported contact, or update the contact it already is.

    A row is an existing contact when that contact carries its entity id, was created
    under its idempotency key, or (with match_identity, for files people prepare) shares
    its import identity, whatever key the row is sent under now. A migration passes
    match_identity=False: its source keeps two same-named records apart and so does the
    import. One such contact takes the row's values (blank values leave a field
    as it is); a row with nothing new is skipped, so replaying a file writes nothing.
    More than one refuses the row with nothing written. The company's own contact is its
    identity on every document and is changed only in Company details: a row that would
    write it, by any match or by carrying ``is_self``, is refused. Every contact is locked
    before matching, so a contact that becomes the company's own meanwhile is seen as such.
    The caller commits."""
    from celerp_contacts.references import lock_contacts

    ids = (await session.execute(
        select(Projection.entity_id).where(Projection.company_id == company_id, Projection.entity_type == "contact")
    )).scalars().all()
    states = {cid: dict(r.state or {}) for cid, r in (await lock_contacts(session, company_id, ids)).items()}
    outcome = ImportOutcome()
    for rec in records:
        label = str(rec.data.get("name") or rec.entity_id)
        if rec.event_type != CONTACT_CREATED:
            outcome.add(rec.entity_id, "rejected", record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            continue
        if "is_self" in rec.data:
            outcome.add(rec.entity_id, "rejected", row_refusal(label, catalog_refusal("contacts.err_import_own_contact")))
            continue
        try:
            require_contact_write_fields(rec.data)
        except HTTPException as exc:
            outcome.add(rec.entity_id, "rejected", row_refusal(label, exc))
            continue
        identity = contact_import_identity(rec.data)
        keyed = await find_event_by_idempotency(session, company_id, rec.idempotency_key)
        # A row sharing the identity of the company's own contact is another contact.
        candidates = {cid for cid, state in states.items() if match_identity and identity and _live(state)
                      and not state.get("is_self")
                      and contact_import_identity(state) == identity}
        for cid in (rec.entity_id, keyed.entity_id if keyed is not None else None):
            if cid in states and _live(states[cid]):
                candidates.add(cid)
        if rec.entity_id in states and not _live(states[rec.entity_id]):
            outcome.add(rec.entity_id, "rejected", record_refused(label, "contact_gone", contact_id=rec.entity_id))
            continue
        if any(states[cid].get("is_self") for cid in candidates):
            outcome.add(rec.entity_id, "rejected", row_refusal(label, catalog_refusal("contacts.err_import_own_contact")))
            continue
        if len(candidates) > 1:
            outcome.add(rec.entity_id, "rejected", record_refused(
                label, "contacts_ambiguous", n=len(candidates), ids=", ".join(sorted(candidates))))
            continue
        contact_id = next(iter(candidates), None)
        state = states[contact_id] if contact_id else None
        incoming = {k: v for k, v in rec.data.items()
                    if v is not None or (contact_id and allow_null_updates and k in _NULLABLE_CONTACT_FIELDS)}
        try:
            require_contact_fields(incoming, state)
        except HTTPException as exc:
            outcome.add(rec.entity_id, "rejected", row_refusal(label, exc))
            continue
        try:
            if contact_id:
                if "contact_type" in incoming:
                    incoming["contact_type"] = _imported_type(state.get("contact_type"), incoming["contact_type"])
                changes = {k: {"old": state.get(k), "new": v} for k, v in incoming.items() if state.get(k) != v}
                if not changes:
                    outcome.add(contact_id, "skipped")
                    continue
                await emit_event(
                    session, company_id=company_id, entity_id=contact_id, entity_type="contact",
                    event_type="crm.contact.updated", data={"fields_changed": changes},
                    actor_id=actor_id, location_id=None, source=rec.source,
                    idempotency_key=str(uuid.uuid4()),
                    metadata_={"import_key": rec.idempotency_key, **({"source_ts": rec.source_ts} if rec.source_ts else {})},
                )
                state.update({k: c["new"] for k, c in changes.items()})
                outcome.add(contact_id, "updated")
                continue
            data = {"contact_type": "customer", **incoming}
            entry = await emit_event(
                session, company_id=company_id, entity_id=rec.entity_id, entity_type="contact",
                event_type=rec.event_type, data=data, actor_id=actor_id, location_id=None,
                source=rec.source, idempotency_key=rec.idempotency_key,
                metadata_={"source_ts": rec.source_ts} if rec.source_ts else {},
            )
            if getattr(entry, "was_deduped", False):
                # The key already wrote something that is no longer a live contact.
                outcome.add(rec.entity_id, "skipped")
                continue
            states[rec.entity_id] = {"entity_type": "contact", **data}
            outcome.add(rec.entity_id, "created")
        except Exception as exc:
            outcome.add(rec.entity_id, "failed", row_refusal(label, exc))
    return outcome


async def create_crm_entity(session, company_id: str, entity_type: str, data: dict):
    return await emit_event(
        session,
        company_id=company_id,
        entity_id=data["id"],
        entity_type="crm",
        event_type=f"crm.{entity_type}.created",
        data=data,
        actor_id=None,
        location_id=None,
        source="api",
        idempotency_key=data["idempotency_key"],
        metadata_={},
    )


async def upsert_contact_from_shopify(company_id: str, customer: dict) -> str:
    """
    Create or update a CRM contact from a Shopify customer dict.
    Returns "created", "updated", or "noop".

    Idempotency key: shopify:customer:{customer_id}
    Maps: id, email, first_name, last_name, phone → CelERP contact fields.
    """
    idem_key = f"shopify:customer:{customer['id']}"
    addr = (customer.get("addresses") or [{}])[0]
    name_parts = [customer.get("first_name", ""), customer.get("last_name", "")]
    name = " ".join(p for p in name_parts if p).strip() or customer.get("email", f"shopify:{customer['id']}")
    data = {
        "name": name,
        "email": customer.get("email"),
        "phone": customer.get("phone") or addr.get("phone"),
        "attributes": {
            "shopify_id": str(customer["id"]),
            "city": addr.get("city"),
            "country": addr.get("country"),
        },
    }
    return await _emit_contact(company_id, idem_key, data)


async def _emit_contact(company_id: str, idem_key: str, data: dict) -> str:
    """Shared contact create-or-update: drop None fields, then upsert (content-based
    dedup, resolved to the contact's stable idem_key). Returns "created", "updated",
    or "noop"; a changed re-import updates the same contact."""
    from celerp.db import SessionLocal
    from celerp.events.engine import connector_upsert

    data = {k: v for k, v in data.items() if v is not None}
    try:
        require_contact_write_fields(data)
        require_contact_fields(data)
    except HTTPException as exc:
        raise ValueError(failure_reason(exc)) from None
    async with SessionLocal() as session:
        outcome = await connector_upsert(
            session, company_id=company_id, entity_type="contact",
            event_type="crm.contact.created", idem_key=idem_key, data=data, origin=None,
        )
        await session.commit()
        return outcome


def _woocommerce_address_text(address: dict | None) -> str | None:
    """Flatten a WooCommerce billing/shipping address into the CRM's address field."""
    address = address or {}
    locality = ", ".join(
        str(v).strip() for v in (
            address.get("city"), address.get("state"), address.get("postcode")
        ) if str(v or "").strip()
    )
    parts = [
        address.get("company"),
        address.get("address_1"),
        address.get("address_2"),
        locality,
        address.get("country"),
    ]
    text = "\n".join(str(v).strip() for v in parts if str(v or "").strip())
    return text or None


async def upsert_contact_from_woocommerce(company_id: str, customer: dict) -> str:
    """Create/update a WooCommerce customer with complete billing/shipping details."""
    idem_key = f"woocommerce:customer:{customer['id']}"
    billing = customer.get("billing") or {}
    shipping = customer.get("shipping") or {}
    first = customer.get("first_name") or billing.get("first_name") or ""
    last = customer.get("last_name") or billing.get("last_name") or ""
    email = customer.get("email") or billing.get("email")
    name = " ".join(p for p in (first, last) if p).strip() or email or f"woocommerce:{customer['id']}"
    data = {
        "name": name,
        "email": email,
        "phone": customer.get("phone") or billing.get("phone"),
        "billing_address": _woocommerce_address_text(billing),
        "shipping_address": _woocommerce_address_text(shipping) or _woocommerce_address_text(billing),
        "attributes": {
            "woocommerce_id": str(customer["id"]),
            "city": billing.get("city"),
            "country": billing.get("country"),
        },
    }
    return await _emit_contact(company_id, idem_key, data)


async def upsert_contact_from_quickbooks(company_id: str, customer: dict) -> str:
    """Create/update a CRM contact from a QuickBooks Customer dict. Idempotency: quickbooks:customer:{Id}."""
    idem_key = f"quickbooks:customer:{customer['Id']}"
    bill_addr = customer.get("BillAddr") or {}
    name = (customer.get("DisplayName") or " ".join(
        p for p in (customer.get("GivenName", ""), customer.get("FamilyName", "")) if p
    ).strip() or f"quickbooks:{customer['Id']}")
    data = {
        "name": name,
        "email": (customer.get("PrimaryEmailAddr") or {}).get("Address"),
        "phone": (customer.get("PrimaryPhone") or {}).get("FreeFormNumber"),
        "attributes": {
            "quickbooks_id": str(customer["Id"]),
            "city": bill_addr.get("City"),
            "country": bill_addr.get("Country"),
        },
    }
    return await _emit_contact(company_id, idem_key, data)


async def upsert_contact_from_stripe(company_id: str, customer: dict,
                                     invoice: dict | None) -> tuple[str, str | None]:
    """The contact of a Stripe invoice's customer, as (outcome, entity_id): the one imported
    for it before (updated from Stripe), else a contact of the company that is the same
    customer (``contact_matches``: email, else name; left as the company keeps it), else a
    new one. A customer deleted in Stripe, or named by id only, is the name and email the
    invoice kept; an imported contact keeps what Stripe does not give.
    With no invoice it is a change to the customer in Stripe: only a contact imported for it
    follows it; anything else is ("skipped", None).
    Idempotency: stripe:customer:{id}."""
    from sqlalchemy import func, or_
    from celerp.connectors.base import contact_matches
    from celerp.db import SessionLocal

    idem_key = f"stripe:customer:{customer['id']}"
    if customer.get("deleted") or customer.get("object") != "customer":
        name, email, phone = (invoice or {}).get("customer_name"), (invoice or {}).get("customer_email"), None
    else:
        name, email, phone = customer.get("name"), customer.get("email"), customer.get("phone")
    scope = (Projection.company_id == uuid.UUID(str(company_id)), Projection.entity_type == "contact")
    async with SessionLocal() as session:
        imported = (await session.execute(select(Projection.entity_id).where(
            *scope, Projection.state["idempotency_key"].as_string() == idem_key).limit(1))).scalar()
        if invoice is None and (imported is None or customer.get("deleted")):
            return "skipped", None
        if imported is None and (email or name):
            keys = [func.lower(Projection.state[k].as_string()) == str(v).strip().lower()
                    for k, v in (("email", email), ("name", name)) if v]
            remote = {"email": email, "phone": phone, "name": name}
            for row in (await session.execute(select(Projection).where(*scope, or_(*keys)))).scalars():
                if _live(row.state or {}) and contact_matches(row.state or {}, remote):
                    return "noop", row.entity_id
    data = {
        "name": name or email or (f"stripe:{customer['id']}" if imported is None else None),
        "email": email,
        "phone": phone,
        "contact_type": "customer" if imported is None else None,
        "attributes": {"stripe_id": str(customer["id"])},
    }
    return await _emit_contact(company_id, idem_key, data), imported or f"contact:{idem_key}"


async def upsert_contact_from_xero(company_id: str, contact: dict) -> str:
    """Create/update a CRM contact from a Xero Contact dict. Idempotency: xero:contact:{ContactID}."""
    idem_key = f"xero:contact:{contact['ContactID']}"
    phones = contact.get("Phones") or []
    phone = next(
        (p.get("PhoneNumber") for p in phones if p.get("PhoneType") == "DEFAULT" and p.get("PhoneNumber")),
        next((p.get("PhoneNumber") for p in phones if p.get("PhoneNumber")), None),
    )
    addr = next((a for a in (contact.get("Addresses") or []) if a.get("City")), {})
    data = {
        "name": contact.get("Name") or f"xero:{contact['ContactID']}",
        "email": contact.get("EmailAddress"),
        "phone": phone,
        "attributes": {
            "xero_id": str(contact["ContactID"]),
            "city": addr.get("City"),
            "country": addr.get("Country"),
        },
    }
    return await _emit_contact(company_id, idem_key, data)
