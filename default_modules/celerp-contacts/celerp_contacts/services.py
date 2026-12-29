# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

import json
import uuid
from collections.abc import Sequence

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update

from celerp.events.engine import emit_event, find_event_by_idempotency
from celerp.importers.results import REFUSED_STATUSES, ImportOutcome, failure_reason, record_refused, row_refusal
from celerp.models.projections import Projection
from celerp.accounting_roles import Refused, catalog_refusal
from celerp.localization.identity import checked_rows, legacy_identity_row
from celerp.localization.language import require_document_language
from celerp.services.account_roles import current_settings
from celerp.services.currencies import require_currency_code, require_email, require_phone
from celerp.services.money import check_typed_amount
from celerp.services.peer_import import SourceRevision
from ui.components.operation_key import FIELD

CONTACT_CREATED = "crm.contact.created"
# The flag of a Stripe customer that was deleted.
_DELETED = "deleted"
CONTACT_WRITE_FIELDS = frozenset({
    "name", "company_name", "website", "email", "phone", "currency",
    "billing_address", "shipping_address", "tax_ids", "contact_type",
    "price_list", "payment_terms", "credit_limit", "attributes", "tags", "document_language",
})


def require_contact_write_fields(values: dict) -> None:
    if set(values) - CONTACT_WRITE_FIELDS:
        raise HTTPException(status_code=422, detail=catalog_refusal("label.not_editable"))


_NULLABLE_CONTACT_FIELDS = frozenset({
    "company_name", "email", "phone", "billing_address", "shipping_address", "currency", "document_language",
})


class CRMImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None
    source_revision: SourceRevision = None  # a connected company's records only
    name_if_new: str | None = None  # the name of a contact this creates when ``data`` states none


def require_contact_fields(values: dict, current: dict | None = None) -> None:
    """Refuse (422) a contact write breaking the rules every contact keeps, whichever door
    it comes through: a name that is not blank, a recognised currency, a phone with enough
    digits, one email address, a document language the app has and a credit limit the books
    can store (money's storage check). ``values`` are the fields the write sets; ``current``
    is the contact as it stands, None for a new one."""
    if (current is None or "name" in values) and not str(values.get("name") or "").strip():
        raise HTTPException(status_code=422, detail=catalog_refusal("contacts.err_name_required"))
    require_currency_code(values.get("currency"))
    require_phone(values.get("phone"))
    require_email(values.get("email"))
    require_document_language(values.get("document_language"))
    check_typed_amount(values.get("credit_limit"))


def imported_tax_ids(data: dict, settings: dict) -> tuple[dict, list[dict]]:
    """An imported row's data with its tax numbers as a ``tax_ids`` list, and the rows converted
    from a plain ``tax_id``. A ``tax_ids`` cell from a CSV file is JSON text and wins over a
    ``tax_id`` beside it (an exported file carries both); a blank cell leaves the field as it is.
    A ``tax_id`` alone becomes one row by the company's country rule, a value over 64 characters
    kept whole under ``other``. Rows that are not JSON or not a list refuse the row (422)."""
    out = {k: v for k, v in data.items() if k not in ("tax_id", "tax_ids")}
    cell, plain = data.get("tax_ids"), data.get("tax_id")
    if isinstance(cell, str) and cell.strip():
        try:
            out["tax_ids"] = json.loads(cell)
        except ValueError:
            raise HTTPException(status_code=422, detail=catalog_refusal("tax_id.err_list")) from None
    elif cell not in (None, ""):
        out["tax_ids"] = cell
    elif isinstance(plain, str) and plain.strip():
        row, _ = legacy_identity_row(plain.strip(), (settings.get("localization") or {}).get("country"), settings)
        out["tax_ids"] = [row]
        return out, [row]
    return out, []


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


def live_successor(states: dict, contact_id: str | None) -> str | None:
    """The live contact ``contact_id`` is now: itself when live, else the contact it was merged
    into, followed to a live one; None when it, or the end of its merges, was deleted. An import
    that names a contact resolves it here, so it lands on the contact the person kept and never
    writes onto a merged or deleted one."""
    seen = set()
    while contact_id in states and contact_id not in seen:
        if _live(states[contact_id]):
            return contact_id
        seen.add(contact_id)
        contact_id = states[contact_id].get("merged_into")
    return None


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
    settings = await current_settings(session, company_id)
    outcome = ImportOutcome()
    for rec in records:
        label = str(rec.data.get("name") or rec.name_if_new or rec.entity_id)
        if rec.event_type != CONTACT_CREATED:
            outcome.add(rec.entity_id, "rejected", record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            continue
        if "is_self" in rec.data:
            outcome.add(rec.entity_id, "rejected", row_refusal(label, catalog_refusal("contacts.err_import_own_contact")))
            continue
        try:
            data, converted = imported_tax_ids(rec.data, settings)
            require_contact_write_fields(data)
        except HTTPException as exc:
            outcome.add(rec.entity_id, "rejected", row_refusal(label, exc))
            continue
        identity = contact_import_identity(data)
        keyed = await find_event_by_idempotency(session, company_id, rec.idempotency_key)
        # A row sharing the identity of the company's own contact is another contact.
        candidates = {cid for cid, state in states.items() if match_identity and identity and _live(state)
                      and not state.get("is_self")
                      and contact_import_identity(state) == identity}
        for cid in (rec.entity_id, keyed.entity_id if keyed is not None else None):
            if (live := live_successor(states, cid)) is not None:
                candidates.add(live)
        if rec.entity_id in states and live_successor(states, rec.entity_id) is None:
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
        if contact_id is None and rec.name_if_new and not data.get("name"):
            data = {**data, "name": rec.name_if_new}
        incoming = {k: v for k, v in data.items()
                    if v is not None or (contact_id and allow_null_updates and k in _NULLABLE_CONTACT_FIELDS)}
        try:
            require_contact_fields(incoming, state)
            if "tax_ids" in incoming:
                incoming["tax_ids"] = checked_rows(
                    incoming["tax_ids"], [*(state or {}).get("tax_ids", []), *converted], settings)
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


async def upsert_contact_from_shopify(company_id: str, customer: dict, *, store: str) -> str:
    """
    Create or update a CRM contact from a Shopify customer dict imported from ``store``.
    Returns "created", "updated", or "noop" (also for a customer erased at Shopify's request).

    Idempotency key: shopify:customer:{customer_id}
    Maps: id, email, first_name, last_name, phone → CelERP contact fields, and the store
    (attributes.shopify_store, SHOPIFY_STORE) that a privacy request naming only an email
    is matched against.
    """
    from celerp.connectors.shopify import SHOPIFY_STORE, customer_key, shop_key
    idem_key = customer_key(customer["id"])
    addr = (customer.get("addresses") or [{}])[0]
    name_parts = [customer.get("first_name", ""), customer.get("last_name", "")]
    name = " ".join(p for p in name_parts if p).strip() or customer.get("email", f"shopify:{customer['id']}")
    data = {
        "name": name,
        "email": customer.get("email"),
        "phone": customer.get("phone") or addr.get("phone"),
        "attributes": {
            "shopify_id": str(customer["id"]),
            SHOPIFY_STORE: shop_key(store),
            "city": addr.get("city"),
            "country": addr.get("country"),
        },
    }
    outcome, _ = await _emit_contact(company_id, idem_key, data, shopify_customer=customer["id"])
    return outcome


async def _shopify_customer(session, company_id, customer_id) -> dict:
    """The contacts a Shopify customer was imported as, by entity id: the one keyed by its id
    first and, when that one was merged away, the live contact it was merged into."""
    from celerp.connectors.shopify import customer_key
    states = await _contact_states(session, company_id, customer_key(customer_id))
    keyed = next(iter(states), None)
    held = dict.fromkeys(e for e in (keyed, live_successor(states, keyed)) if e is not None)
    return {eid: states[eid] for eid in held}


async def shopify_customer_contacts(company_id: str, customer_id) -> dict:
    """The contacts this company holds for a Shopify customer, by entity id (_shopify_customer)."""
    from celerp.db import SessionLocal
    async with SessionLocal() as session:
        return await _shopify_customer(session, company_id, customer_id)


async def _shopify_values(session, company_id, imported: dict, kept: str, key: str,
                          personal) -> dict:
    """What the Shopify customer gave each personal field: its imported contact's values,
    and what Shopify's later updates wrote onto the contact it was merged into."""
    from celerp.connectors.shopify import CUSTOMER_PLACE
    from celerp.models.ledger import LedgerEntry
    given: dict[str, set] = {}

    def add(values: dict) -> None:
        for field in personal:
            if values.get(field) is not None:
                given.setdefault(field, set()).add(values[field])
        for field in CUSTOMER_PLACE:
            if (values.get("attributes") or {}).get(field) is not None:
                given.setdefault(field, set()).add(values["attributes"][field])

    add(imported)
    rows = (await session.execute(select(LedgerEntry.data).where(
        LedgerEntry.company_id == uuid.UUID(str(company_id)), LedgerEntry.entity_id == kept,
        LedgerEntry.metadata_["import_key"].as_string() == key))).scalars().all()
    for data in rows:
        add({k: c.get("new") for k, c in ((data or {}).get("fields_changed") or {}).items()})
    return given


def _scrubbed(values: dict, erased, anonymized: dict) -> dict:
    """``values`` with each personal field ``erased`` says the customer gave set as the
    erasure leaves it, and each such city or country taken out of its attributes."""
    from celerp.connectors.shopify import CUSTOMER_PLACE
    out = dict(values)
    for field in anonymized:
        if out.get(field) is not None and erased(field, out[field]):
            out[field] = anonymized[field]
    if isinstance(out.get("attributes"), dict):
        out["attributes"] = {k: v for k, v in out["attributes"].items()
                             if not (k in CUSTOMER_PLACE and v is not None and erased(k, v))}
    return out


async def _scrub_history(session, company_id, entity_id: str, erased, anonymized: dict) -> None:
    """Rewrite the contact's earlier events so none keeps a value ``erased`` says the
    customer gave: History shows none and a replay of the ledger brings none back. A
    rewritten event no longer holds the content its idempotency key was made from, so it is
    keyed as erased, and the same content imported again is written. A contact's events hold
    no money, so the books are as they were."""
    from celerp.models.ledger import LedgerEntry
    from celerp.services.ledger_display import CHANGE_VALUES
    cid = uuid.UUID(str(company_id))
    rows = (await session.execute(select(LedgerEntry.id, LedgerEntry.data).where(
        LedgerEntry.company_id == cid, LedgerEntry.entity_id == entity_id))).all()
    for row_id, data in rows:
        data = data or {}
        scrubbed = _scrubbed(data, erased, anonymized)
        if isinstance(data.get("fields_changed"), dict):
            scrubbed["fields_changed"] = {
                field: {k: (_scrubbed({field: v}, erased, anonymized)[field] if k in CHANGE_VALUES else v)
                        for k, v in change.items()} if isinstance(change, dict) else change
                for field, change in data["fields_changed"].items()}
        if scrubbed != data:
            await session.execute(update(LedgerEntry).where(
                LedgerEntry.company_id == cid, LedgerEntry.id == row_id).values(
                data=scrubbed, idempotency_key=f"shopify-erased:{row_id}"))


async def redact_shopify_customer(company_id: str, customer_id) -> None:
    """Anonymize what a Shopify customer was imported as: its contact stays, named by the
    customer's Shopify id as an import without a name is, with no email, phone, city or
    country. When the person merged it into a contact of their own, that contact loses only
    the values Shopify gave it (_shopify_values); its own stay. The contacts' earlier events
    lose the same values (_scrub_history). Runs under the company's lock, the lock a rebuild
    of its records takes, with the contacts locked and read again, so no write or replay
    lands mid-erasure. Safe to run again. Not undoable: the store's customer asked for the
    erasure."""
    from celerp.connectors.shopify import anonymized_customer, customer_key
    from celerp.db import SessionLocal
    from celerp.services.company_lock import lock_company
    from celerp_contacts.migration_sink import CONTACT
    from celerp_contacts.references import lock_contacts
    anonymized = anonymized_customer(customer_id)
    key = customer_key(customer_id)
    async with SessionLocal() as session:
        await lock_company(session, uuid.UUID(str(company_id)))
        locked: set = set()
        while set(held := await _shopify_customer(session, company_id, customer_id)) - locked:
            locked |= set(held)
            await lock_contacts(session, uuid.UUID(str(company_id)), sorted(locked))
        keyed = next(iter(held), None)
        given = None
        for eid, state in held.items():
            if eid == keyed:
                def erased(field, value):
                    return True
            else:
                if given is None:
                    given = await _shopify_values(session, company_id, held[keyed], eid, key, anonymized)

                def erased(field, value, given=given):
                    return value in given.get(field, ())
            await _scrub_history(session, company_id, eid, erased, anonymized)
            changes = _scrubbed(state, erased, anonymized)
            changed = {k: {"new": v} for k, v in changes.items() if state.get(k) != v}
            if changed:
                await emit_event(
                    session, company_id=company_id, entity_id=eid, entity_type=CONTACT,
                    event_type="crm.contact.updated", data={"fields_changed": changed},
                    actor_id=None, location_id=None, source="connector",
                    idempotency_key=f"shopify-redact:{eid}:{uuid.uuid4()}", metadata_={})
        await session.commit()


class ContactGone(Refused):
    """A platform's record names a contact the person deleted: nothing was written."""


async def _contact_states(session, company_id, idem_key: str) -> dict:
    """The company's contacts by entity id, the one imported under ``idem_key`` first; empty
    when none was. The rest are read only when that one is not live, for live_successor."""
    from celerp_contacts.migration_sink import CONTACT
    scope = (Projection.company_id == uuid.UUID(str(company_id)), Projection.entity_type == CONTACT)
    row = (await session.execute(select(Projection.entity_id, Projection.state).where(
        *scope, Projection.state[FIELD].as_string() == idem_key).limit(1))).first()
    if row is None:
        return {}
    states = {row[0]: dict(row[1] or {})}
    if not _live(states[row[0]]):
        for eid, state in (await session.execute(select(Projection.entity_id, Projection.state).where(*scope))).all():
            states.setdefault(eid, dict(state or {}))
    return states


async def _emit_contact(company_id: str, idem_key: str, data: dict,
                        on_create: dict | None = None, shopify_customer=None) -> tuple[str, str]:
    """Shared contact create-or-update of a platform's record, as (outcome, entity_id): drop
    None fields, then upsert (content-based dedup, resolved to the contact's stable idem_key);
    outcome "created", "updated" or "noop". ``on_create`` holds what only a new contact is
    given (connector_upsert), so the same record met again is the same content. A contact a person merged into another is followed
    (live_successor): the change lands on the contact they kept, its attributes kept beside the
    platform's, through the contact import's own writer. One they deleted refuses the record.
    ``shopify_customer`` is the record's Shopify customer id: one Shopify had erased is not
    written again (customer_erased)."""
    from celerp.connectors.shopify_compliance import customer_erased
    from celerp.db import SessionLocal
    from celerp.events.engine import connector_upsert

    data = {k: v for k, v in data.items() if v is not None}
    async with SessionLocal() as session:
        if shopify_customer is not None and await customer_erased(session, shopify_customer):
            return "noop", f"contact:{idem_key}"
        states = await _contact_states(session, company_id, idem_key)
        keyed = next(iter(states), None)
        try:
            require_contact_write_fields(data)
            if keyed is None:
                require_contact_fields({**(on_create or {}), **data})
            else:
                require_contact_fields(data, states[keyed])
        except HTTPException as exc:
            raise ValueError(failure_reason(exc)) from None
        if keyed is None or _live(states[keyed]):
            outcome = await connector_upsert(
                session, company_id=company_id, entity_type="contact",
                event_type=CONTACT_CREATED, idem_key=idem_key, data=data, on_create=on_create,
                origin=None,
            )
            await session.commit()
            return outcome, keyed or f"contact:{idem_key}"
        target = live_successor(states, keyed)
        if target is None:
            raise ContactGone("import.record.contact_gone", contact_id=keyed)
        if isinstance(data.get("attributes"), dict):
            data["attributes"] = {**(states[target].get("attributes") or {}), **data["attributes"]}
        result = await import_contact_records(session, company_id, None, [CRMImportRecord(
            entity_id=target, event_type=CONTACT_CREATED, data=data, source="connector",
            idempotency_key=idem_key)], match_identity=False)
        (rec,) = result.records
        if rec.status in REFUSED_STATUSES:
            raise Refused.of(rec.message) if isinstance(rec.message, dict) else ValueError(str(rec.message))
        await session.commit()
        return {"updated": "updated"}.get(rec.status, "noop"), rec.entity_id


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


async def upsert_contact_from_woocommerce(company_id: str, customer: dict) -> tuple[str, str]:
    """Create/update a WooCommerce customer with complete billing/shipping details, as
    (outcome, the live contact it is); ContactGone when the person deleted it."""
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
    outcome, _ = await _emit_contact(company_id, idem_key, data)
    return outcome


async def upsert_contact_from_stripe(company_id: str, customer: dict,
                                     invoice: dict | None) -> tuple[str, str | None]:
    """The contact of a Stripe invoice's customer, as (outcome, entity_id): the one imported
    for it before (updated from Stripe; followed to the contact it was merged into), else a
    contact of the company that is the same customer (``contact_matches``: email, else name;
    left as the company keeps it), else a new one. When the person deleted the imported one
    and no contact matches, the record is refused, naming the way out: add a contact for the
    customer. A customer deleted in Stripe, or named by id only, is the name and email the
    invoice kept; an imported contact keeps what Stripe does not give.
    With no invoice it is a change to the customer in Stripe: only a live contact imported for
    it follows it; anything else is ("skipped", None).
    Idempotency: stripe:customer:{id}."""
    from celerp_contacts.migration_sink import CONTACT
    from sqlalchemy import func, or_
    from celerp.connectors.base import contact_matches
    from celerp.db import SessionLocal

    idem_key = f"stripe:customer:{customer['id']}"
    if customer.get(_DELETED) or customer.get("object") != "customer":
        name, email, phone = (invoice or {}).get("customer_name"), (invoice or {}).get("customer_email"), None
    else:
        name, email, phone = customer.get("name"), customer.get("email"), customer.get("phone")
    scope = (Projection.company_id == uuid.UUID(str(company_id)), Projection.entity_type == CONTACT)
    async with SessionLocal() as session:
        states = await _contact_states(session, company_id, idem_key)
        imported = next(iter(states), None)
        gone = imported is not None and live_successor(states, imported) is None
        if invoice is None and (imported is None or gone or customer.get(_DELETED)):
            return "skipped", None
        if (imported is None or gone) and (email or name):
            keys = [func.lower(Projection.state[k].as_string()) == str(v).strip().lower()
                    for k, v in (("email", email), ("name", name)) if v]
            remote = {"email": email, "phone": phone, "name": name}
            for row in (await session.execute(select(Projection).where(*scope, or_(*keys)))).scalars():
                if _live(row.state or {}) and contact_matches(row.state or {}, remote):
                    return "noop", row.entity_id
    if gone:
        raise Refused("connectors.stripe_contact_deleted", name=states[imported].get("name") or imported,
                      customer=str(customer["id"]))
    data = {"name": name or email, "email": email, "phone": phone,
            "attributes": {"stripe_id": str(customer["id"])}}
    return await _emit_contact(company_id, idem_key, data, on_create={
        "name": f"stripe:{customer['id']}", "contact_type": "customer"})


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
    outcome, _ = await _emit_contact(company_id, idem_key, data)
    return outcome
