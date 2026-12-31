# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import copy
import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from celerp.accounting_roles import Refused, catalog_refusal, period_locked_refusal, refusal
from celerp.events.schemas import EVENT_SCHEMA_MAP
from celerp.models.ledger import LedgerEntry
from celerp.models.projections import Projection
from celerp.projections.engine import ITEM_BIRTHS, ProjectionEngine
from celerp.services.document_lines import (
    MemoDraw,
    MemoReturn,
    assert_document_item_uniqueness,
    assert_drawn_lines_authorized,
    assert_memo_draws_kept,
    assert_line_holds_respected,
    assert_new_references_eligible,
    assert_protected_lines_kept,
    converted_from_memo,
    line_id_counts,
    linked_items,
    normalize_line_ids,
)
from celerp.services.peer_lines import (
    HEADER_KEYS, FundChoiceGrant, inbound_keys, journal_inbound_keys, judge_header_keys, judge_line_keys,
    keep_fund_choices, mark_journal, refuse_inbound,
)
from celerp.services.business_time import business_date_of
from celerp.services.money import to_float
from celerp.services.units import NET_WEIGHT_WRITES, SEALED_NET_WEIGHT
from celerp.services.payments import STRIPE


def apply_event(state: dict, event: LedgerEntry) -> dict:
    return ProjectionEngine.replay(state, event)


STRIPE_OWNED_PAYMENT = refusal(
    "error.payment_stripe_owned",
    "This payment was received through Stripe, so it can only be refunded or reversed in Stripe.")
STRIPE_HELD_DOCUMENT = refusal(
    "error.document_paid_through_stripe",
    "This document holds a payment received through Stripe, and only a refund in Stripe takes it off. "
    "Refund it in Stripe and void any other payments first.")
PAYMENT_NOT_NAMED = refusal(
    "error.payment_not_named",
    "A payment can be taken off a document only by naming it, and a deletion keeps its place.")
# The list writes that carry the totals they give the list (emit_event).
LIST_TOTALLED_EVENTS = frozenset({"list.created", "list.updated"})
# Every event that takes a received payment back off a document.
PAYMENT_REMOVAL_EVENTS = frozenset({"doc.payment.voided", "doc.payment.deleted", "doc.payment.refunded"})

# Every event that changes a journal entry, restoring ones included.
_JOURNAL_CHANGES = frozenset({"acc.journal_entry.created", "acc.journal_entry.posted", "acc.journal_entry.voided"})


async def _stripe_receipts(session, company_id, entity_id) -> list[dict]:
    """The ``doc.payment.received`` events the Stripe intake wrote on this document.
    The ledger records which writer received each payment; the method is free text
    that a connector or a person can also set to "stripe"."""
    return list((await session.execute(
        select(LedgerEntry.data).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.entity_id == entity_id,
            LedgerEntry.event_type == "doc.payment.received",
            LedgerEntry.source == STRIPE,
        )
    )).scalars().all())


async def stripe_receipt_references(session, company_id, entity_id, *, managed: bool = False) -> set[str]:
    """References (Stripe PaymentIntents) of the payments on this document received
    through Stripe: each is real for good, managed or not, linked to Stripe or not, so
    it is never deleted. With *managed*, only those the intake recorded as Stripe's
    to manage: paid on a page that carried the books it is recorded on
    (``stripe_managed``). A payment taken before payment pages carried their books is
    the company's to manage, like any other.

    A payment is found by its reference, never by its index: a deletion made before
    deletions kept their place renumbered the payments after it, so the index a
    receipt was recorded at can since belong to another payment."""
    return {data["reference"] for data in await _stripe_receipts(session, company_id, entity_id)
            if data.get("reference") and (not managed or data.get("stripe_managed") is True)}


def is_stripe_receipt(payment: dict, references: set[str]) -> bool:
    """Whether *payment* is one of the Stripe receipts *references* names."""
    return payment.get("method") == STRIPE and payment.get("reference") in references


async def stripe_payment_indexes(session, company_id, entity_id, payments: list[dict]) -> set[int]:
    """Indexes of the payments on this document that Stripe manages
    (``stripe_receipt_references``) and that are still linked to Stripe.

    Stripe holds the money for these, so only Stripe can give it back. Once Stripe is
    disconnected a payment is no longer linked to it (``stripe_released_at``) and is
    refunded or voided here like any other.
    """
    if not any(p.get("method") == STRIPE for p in payments):
        return set()
    managed = await stripe_receipt_references(session, company_id, entity_id, managed=True)
    return {p.get("index") for p in payments if is_stripe_receipt(p, managed) and not p.get("stripe_released_at")}


async def refuse_stripe_payment_removal(session, company_id, entity_id, payments: list[dict],
                                        index, event_type: str) -> None:
    """422 when *event_type* would take the payment at *index* off the document while
    Stripe holds its money (``stripe_payment_indexes``), or would delete a payment
    received through Stripe (``stripe_receipt_references``). A payment a person
    recorded on the document from the unmatched payments, and that nothing followed on
    since (``payments.returnable_payments``), may be deleted: that puts it back with them
    (``payments.return_unmatched``)."""
    payment = next((p for p in payments if p.get("index") == index), None)
    if event_type == "doc.payment.deleted" and payment is not None:
        from celerp.services.payments import returnable_payments
        if index in await returnable_payments(session, company_id, entity_id, payments):
            return
    if index in await stripe_payment_indexes(session, company_id, entity_id, payments):
        raise HTTPException(status_code=422, detail=STRIPE_OWNED_PAYMENT)
    if (event_type == "doc.payment.deleted" and payment is not None
            and is_stripe_receipt(payment, await stripe_receipt_references(session, company_id, entity_id))):
        raise HTTPException(status_code=422, detail=catalog_refusal("error.stripe_receipt_kept"))


async def stripe_held_refusal(session, company_id, entity_id, payments: list[dict]) -> dict | None:
    """``STRIPE_HELD_DOCUMENT`` when a payment on the document still holds money that
    only a refund in Stripe takes off (``refuse_stripe_payment_removal`` refuses it here),
    else None. A change refused for the document's payments names this instead of
    "void the payments", which would be refused. A payment deleting puts back with the
    unmatched payments (``payments.returnable_payments``) is left out."""
    held = await stripe_payment_indexes(session, company_id, entity_id, payments)
    if not held:
        return None
    from celerp.services.money import to_decimal
    from celerp.services.payments import returnable_payments
    returnable = await returnable_payments(session, company_id, entity_id, payments)
    if any(p.get("index") in held and p.get("status") == "active"
           and to_decimal(p.get("amount") or 0) > to_decimal(p.get("refunded") or 0)
           and p.get("index") not in returnable for p in payments):
        return STRIPE_HELD_DOCUMENT
    return None


async def _refuse_stripe_payment_removal(session, kwargs: dict) -> None:
    """``refuse_stripe_payment_removal`` for every writer, except a change Stripe itself
    reports: a refund (``payments.receive_refund``) or a share it detached from the
    invoice (``routes_payments.record_stripe_detach``)."""
    if (kwargs.get("event_type") in ("doc.payment.refunded", "doc.payment.deleted")
            and kwargs.get("source") == STRIPE):
        return
    row = await session.get(Projection, (kwargs.get("company_id"), kwargs.get("entity_id")))
    if row is None or row.entity_type != "doc":
        return
    # A refund naming no payment, or a deletion by list position (the shape deletions
    # had before they kept their place), cannot be checked against the payment it
    # takes off; no writer may emit either.
    data = kwargs.get("data") or {}
    if data.get("payment_index") is None or (kwargs["event_type"] == "doc.payment.deleted"
                                             and data.get("tombstone") is not True):
        raise HTTPException(status_code=422, detail=PAYMENT_NOT_NAMED)
    await refuse_stripe_payment_removal(session, kwargs["company_id"], kwargs["entity_id"],
                                        (row.state or {}).get("payments", []),
                                        data["payment_index"], kwargs["event_type"])


async def find_event_by_idempotency(session, company_id, idempotency_key: str | None) -> LedgerEntry | None:
    """Return the event already committed for this company/key, if any.

    Idempotency belongs to the canonical ledger, not to individual callers.
    Routes use this before allocating numbers/codes or repeating secondary work;
    ``emit_event`` remains the unique-constraint race backstop.
    """
    if not idempotency_key:
        return None
    return (await session.execute(
        select(LedgerEntry).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.idempotency_key == idempotency_key,
        ).limit(1)
    )).scalars().first()


def request_fingerprint(request) -> str:
    """The digest a request key is bound to: the whole request, canonical JSON."""
    return hashlib.sha256(json.dumps(request, sort_keys=True, default=str).encode()).hexdigest()[:32]


def refuse_other_request(bound: str | None, request) -> None:
    """409 (request.key_reused) unless ``request`` is the one its key was bound to (``bound``,
    the fingerprint stored at the key's first use)."""
    if bound != request_fingerprint(request):
        raise HTTPException(status_code=409, detail=catalog_refusal("request.key_reused"))


async def keyed_event(session, company_id, idempotency_key: str, request) -> LedgerEntry | None:
    """The event committed under ``idempotency_key``, when it was written for this same
    ``request`` (its metadata ``request`` the fingerprint); None when the key is unused. One
    rule for every request key: the same key with the same request answers what the first did,
    with any other request it is refused (refuse_other_request)."""
    stored = await find_event_by_idempotency(session, company_id, idempotency_key)
    if stored is not None:
        refuse_other_request((stored.metadata_ or {}).get("request"), request)
    return stored


def write_period_lock(company, lock_date: str | None, user_id) -> None:
    """Lock *company*'s books through the ISO *lock_date*, recorded as set by *user_id*,
    or unlock them when *lock_date* is None. The caller holds the company row and commits."""
    from celerp.services.company_settings import clear_change, record_change

    settings = dict(company.settings or {})
    if lock_date:
        settings["lock_date"] = lock_date
        record_change(settings, "lock_date", user_id)
    else:
        settings.pop("lock_date", None)
        clear_change(settings, "lock_date")
    company.settings = settings


async def _check_period_lock(session, company_id, data: dict) -> None:
    """Reject events whose effective date falls within a locked period."""
    from celerp.models.company import Company

    company = await session.get(Company, company_id)
    if not company:
        return
    lock_date_str = (company.settings or {}).get("lock_date")
    if not lock_date_str:
        return
    try:
        lock_date = date.fromisoformat(lock_date_str)
    except (ValueError, TypeError):
        return
    event_date_str = data.get("reversed_on") or data.get("ts") or data.get("issue_date") or data.get("date")
    try:
        event_date = date.fromisoformat(business_date_of(event_date_str, (company.settings or {}).get("timezone")))
    except Refused as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from exc
    if event_date <= lock_date:
        raise HTTPException(
            status_code=422,
            detail=period_locked_refusal(lock_date_str),
        )


class ConnectorIdentityConflict(Exception):
    """A platform record resolves to two different Celerp records."""


async def _connector_entity_id(
    session, company_id, entity_type: str, idem_key: str,
    external_identity: tuple[str, str] | None = None,
) -> tuple[str | None, bool]:
    """The entity_id of an existing projection this connector record maps to (or None),
    and whether it was found only by ``external_identity``.

    Records are resolved by their stable ``idempotency_key`` (stored in projection
    state), not a freshly-minted entity_id — so a re-import updates the SAME projection
    instead of duplicating it. This includes records imported before the deterministic
    -id scheme, which stored a random-uuid entity_id: the backfill migration
    (`e4f5a6b7c8d9`) stamps ``idempotency_key`` onto those rows so they resolve here too.

    ``external_identity`` is ``(field, value)``: the platform id as a Celerp record
    carries it once Celerp itself created the record on the platform. A record found
    only that way is Celerp's own; one found by each route, differently, is a
    conflict and nothing is written.
    """
    import uuid as _uuid

    scope = (
        Projection.company_id == _uuid.UUID(str(company_id)),
        Projection.entity_type == entity_type,
    )
    by_key = (await session.execute(
        select(Projection.entity_id)
        .where(*scope, Projection.state["idempotency_key"].as_string() == idem_key)
        .limit(1)
    )).scalar()
    if external_identity is None:
        return by_key, False
    field, value = external_identity
    by_external = (await session.execute(
        select(Projection.entity_id)
        .where(*scope, Projection.state[field].as_string() == value)
        .limit(2)
    )).scalars().all()
    ids = {i for i in (by_key, *by_external) if i is not None}
    if len(ids) > 1:
        raise ConnectorIdentityConflict(
            f"{field} {value} belongs to more than one record: {', '.join(sorted(ids))}"
        )
    return next(iter(ids), None), by_key is None and bool(by_external)


async def connector_upsert(
    session, *, company_id, entity_type: str, event_type: str, idem_key: str, data: dict,
    external_identity: tuple[str, str] | None = None, on_create: dict | None = None,
    update=None, metadata_: dict | None = None, origin: str | None,
) -> str:
    """Create-or-update a projection from a connector payload. ``origin``: where the record
    came from (peer_lines.ORIGINS), or None for a record that is the company's own (a shop
    platform's order); each connector states it.

    Returns "created" (new projection), "updated" (existing projection, changed
    content), or "noop" (this is the content last applied, or the record is one
    Celerp created on the platform, found only by ``external_identity``: Celerp owns
    it, so nothing is written). Raises ConnectorIdentityConflict when
    ``external_identity`` and ``idem_key`` resolve to different projections.

    ``idem_key`` (the stable platform id) is stored in projection state so a re-import
    resolves the SAME projection; the event's idempotency key varies with the content,
    so an unchanged re-import dedups (no-op) while a changed one updates. Content the record
    had before a later change (a payment taken back) is a change again, keyed on the event it
    follows. ``on_create``
    holds fields written only when the record is created (an item's starting status);
    they are not part of the content, so a re-import never writes them again.

    ``update`` applies a changed re-import to the existing projection the way an edit
    would: ``await update(session, entity_id, data, event_idem)`` writes the change
    under ``event_idem`` and returns False when nothing differs. Without it the
    caller's ``event_type`` is emitted for the existing projection too.

    ``metadata_`` goes on the creating event only (where the record came from, such as
    the first sync that imported it); an update of an existing projection carries none.
    """
    import hashlib
    import json as _json
    import re
    import uuid as _uuid

    existing_id, external_only = await _connector_entity_id(
        session, company_id, entity_type, idem_key, external_identity
    )
    if external_only:
        return "noop"

    data = {**data, "idempotency_key": idem_key}  # stable identity in state (rebuild-safe)
    entity_id = existing_id or f"{entity_type}:{idem_key}"

    content = _json.dumps(
        {k: v for k, v in data.items() if k != "idempotency_key"}, sort_keys=True, default=str
    )
    event_idem = f"{idem_key}:{hashlib.sha1(content.encode()).hexdigest()[:12]}"

    cid = _uuid.UUID(str(company_id))
    if await find_event_by_idempotency(session, cid, event_idem):
        last_id, last_key = (await session.execute(
            select(LedgerEntry.id, LedgerEntry.idempotency_key).where(
                LedgerEntry.company_id == cid, LedgerEntry.entity_id == entity_id,
                LedgerEntry.idempotency_key.regexp_match(f"^{re.escape(idem_key)}:[0-9a-f]{{12}}(:after:[0-9]+)?$"),
            ).order_by(LedgerEntry.id.desc()).limit(1))).first() or (None, event_idem)
        if last_key.split(":after:")[0] == event_idem:
            return "noop"
        event_idem = f"{event_idem}:after:{last_id}"
    if existing_id and update is not None:
        return "updated" if await update(session, existing_id, data, event_idem) else "noop"
    if not existing_id and on_create:
        data = {**on_create, **data}

    await emit_event(
        session,
        # A platform's codes are recorded as the platform holds them; a duplicate is
        # reported by the resolver and Doctor rather than failing the sync.
        preserve_external_code_conflicts=entity_type == "item",
        origin=origin,
        company_id=company_id,
        entity_id=entity_id,
        entity_type=entity_type,
        event_type=event_type,
        data=data,
        actor_id=None,
        location_id=None,
        source="connector",
        idempotency_key=event_idem,
        metadata_={} if existing_id else dict(metadata_ or {}),
    )
    return "updated" if existing_id else "created"


def _touches_physical_codes(state: dict, event_type: str, data: dict) -> bool:
    """True when an item event can change which physical codes the item resolves by.

    That is any event setting a barcode or RFID / EPC, by data shape, or any event
    that moves an item out of a status excluded from resolution (merged back to
    available, say), probed by applying the event to the item in an excluded status.
    A probe that cannot be evaluated counts as touching, so the check still runs.
    """
    from celerp.inventory_codes import PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES
    from celerp.services.physical_codes import PHYSICAL_CODE_FIELDS

    changed = data.get("fields_changed")
    if any(
        field in data or (isinstance(changed, dict) and field in changed)
        for field in PHYSICAL_CODE_FIELDS
    ):
        return True
    # A status change on a live item can only drop its codes from resolution, never
    # add one, so only an item in an excluded status needs the probe (and the lock).
    if str(state.get("status") or "").lower() not in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES:
        return False
    try:
        probe = ProjectionEngine._apply(dict(state), event_type, data)
    except Exception:
        return True
    return str(probe.get("status") or "").lower() not in PHYSICAL_CODE_RESOLVE_EXCLUDED_STATUSES


async def _record_lot_account(session, kwargs: dict, previous_state: dict | None) -> None:
    """A new lot records the inventory account its value is booked into when its writer
    books it: a receipt or a production run names the account it debits, a part of a lot
    keeps the lot's, and stock entered with no purchase behind it takes the opening
    inventory account when it is booked as opening stock (lot_origin.draft_boundary,
    lot_origin.recognize_opening_lots). Stock a migration brings in keeps the account its
    source books held it in. Nothing else is guessed: a snapshot of another system's item
    records none until its stock is placed, which the writer bringing it in does at once
    (lot_origin.place_company_stock). Only a move changes it (lot_origin.
    move_lot_accounts), and only from the account the mover read, so a move made on a stale
    read is refused rather than applied over a later one; its entry moves the value with it."""
    from celerp.accounting_roles import LOT_ACCOUNT_FIELD, refusal
    from celerp.services.account_roles import source_lot_account

    data = kwargs["data"]
    if kwargs["event_type"] in ITEM_BIRTHS and previous_state is None:
        if (kwargs["event_type"] == "item.created" and kwargs.get("source") == "migration"
                and LOT_ACCOUNT_FIELD not in data and str(data.get("status") or "").lower() != "draft"):
            code = await source_lot_account(session, kwargs["company_id"])
            if code:
                data[LOT_ACCOUNT_FIELD] = code
        return
    current = (previous_state or {}).get(LOT_ACCOUNT_FIELD)
    if kwargs["event_type"] in ("item.inventory_account.recorded", "item.consignment.bought"):
        # An older lot that recorded none takes the one the upgrade or the user places it on,
        # and consigned goods take the one the bill that buys them debits.
        if current:
            raise HTTPException(status_code=409, detail=refusal(
                "inventory.account_already_recorded",
                "This stock already records its inventory account."))
        return
    if kwargs["event_type"] == "item.inventory_account.moved":
        if not current or current != data.get("from_account"):
            raise HTTPException(status_code=409, detail=refusal(
                "inventory.account_moved_since",
                "This stock has moved to another inventory account since it was read. Select Try again."))
        return
    changed = data.get("fields_changed")
    if LOT_ACCOUNT_FIELD in data:
        written = data[LOT_ACCOUNT_FIELD]
    elif isinstance(changed, dict) and LOT_ACCOUNT_FIELD in changed:
        change = changed[LOT_ACCOUNT_FIELD]
        written = change.get("new") if isinstance(change, dict) else change
    else:
        return
    if written != current:
        raise HTTPException(
            status_code=422,
            detail=refusal(
                "inventory.account_locked_after_booking",
                "An item's inventory account is recorded when its stock is booked and cannot be changed."),
        )


def _record_consignor_payable(kwargs: dict, previous_state: dict | None) -> None:
    """A consigned lot records the account its sale is owed to the consignor on when it is
    first sold, and a lot born from it (a part of it, or goods a customer returns) keeps
    it. No later event may change it: the payable recognized there is cleared there."""
    from celerp.accounting_roles import CONSIGNOR_PAYABLE_FIELD, refusal

    if kwargs["event_type"] in ITEM_BIRTHS and previous_state is None:
        return
    current = (previous_state or {}).get(CONSIGNOR_PAYABLE_FIELD)
    data = kwargs["data"]
    if kwargs["event_type"] == "item.consignor_payable.recorded":
        if current:
            raise HTTPException(status_code=409, detail=refusal(
                "inventory.consignor_payable_already_recorded",
                "This stock already records its consignor payable account."))
        return
    changed = data.get("fields_changed")
    if CONSIGNOR_PAYABLE_FIELD in data:
        written = data[CONSIGNOR_PAYABLE_FIELD]
    elif isinstance(changed, dict) and CONSIGNOR_PAYABLE_FIELD in changed:
        change = changed[CONSIGNOR_PAYABLE_FIELD]
        written = change.get("new") if isinstance(change, dict) else change
    else:
        return
    if written != current:
        raise HTTPException(
            status_code=422,
            detail=refusal(
                "inventory.consignor_payable_locked_after_sale",
                "The account a consigned item's sale is owed on is recorded when it is "
                "first sold and cannot be changed."),
        )


# Item events whose writer may say an archived or expired lot keeps its stock on the
# books: Archive, Expire, and the upgrade that recognizes what older releases archived.
_ON_BOOKS_WRITERS = frozenset({"item.status.set", "item.expired", "item.updated", "item.inventory_on_books.recorded"})


NET_WEIGHT_KEYS = frozenset({"quantity", "sell_by", "weight", "weight_unit"})


async def _seal_net_weight(session, kwargs: dict, previous_state: dict | None) -> None:
    """An item sold by a weight unit stores that unit as its weight unit and its quantity as
    its weight (units.net_weight_fields), whatever its writer passes and whichever event
    writes it: a create or edit that leaves it otherwise (a copied mother or template, a
    category default, a changed sell unit) and every event that changes its quantity or weight
    (a sale, return, split, adjustment, consumption or production). An item that keeps, as it
    was, a weight an earlier release stored in another weight unit keeps it: neither figure
    can be read as the other (units.net_weight_in_other_unit), so only a person resolves it; so
    does a lot a merge creates from sources that all keep one (its metadata names them).
    Recorded in the event (an edit's fields_changed, a create's fields, any other event's
    units.SEALED_NET_WEIGHT, which the projection applies), so a replay stores what the write
    stored. The item (``previous_state``) and the units are read under the company lock
    emit_event already holds, as its last holder committed them (company_lock.held_company),
    so the engine takes no lock of its own. A change of sell unit without the quantity in the
    new unit is refused (units.net_weight_refusal), never stored as the old number under the
    new unit; so is a weight given under the old preset key weight_g that is not the quantity,
    judged as the weight the projection lands from it."""
    event_type = kwargs["event_type"]
    before = previous_state or {}
    after = ProjectionEngine._apply(before, event_type, kwargs["data"])
    if event_type not in NET_WEIGHT_WRITES and all(after.get(k) == before.get(k) for k in NET_WEIGHT_KEYS):
        return
    from celerp.services.company_lock import held_company
    from celerp.services.field_schema import LEGACY_CATEGORY_FIELDS
    from celerp.services.units import WEIGHT_FIELDS, build_unit_map, net_weight_fields, net_weight_refusal, units_of

    unit_map = build_unit_map(units_of(await held_company(session, kwargs["company_id"])))
    given = ({k: (c or {}).get("new") for k, c in kwargs["data"]["fields_changed"].items()}
             if event_type == "item.updated" else kwargs["data"])
    # The weight fields a writer passes are replaced below, so only the quantity is judged, and
    # a weight the item takes from an old preset key (weight_g, which the projection lands on
    # the weight: LEGACY_CATEGORY_FIELDS) is judged as the weight it lands, naming that key. A
    # writer that also passes the weight it derives from the quantity (an item write's resolved
    # amounts) does not hide the key: it is judged as it lands without the writer's weight.
    legacy = next(old for old, core in LEGACY_CATEGORY_FIELDS.items() if core == "weight")
    lands = after
    if event_type in NET_WEIGHT_WRITES and "weight" in given and legacy in {
            **given, **(given.get("attributes") if isinstance(given.get("attributes"), dict) else {})}:
        unweighed = {k: v for k, v in (kwargs["data"]["fields_changed"] if event_type == "item.updated"
                                       else kwargs["data"]).items() if k not in WEIGHT_FIELDS}
        lands = ProjectionEngine._apply(before, event_type, {**kwargs["data"], "fields_changed": unweighed}
                                        if event_type == "item.updated" else unweighed)
    landed = ({"weight": lands.get("weight")} if event_type in NET_WEIGHT_WRITES and (
        lands is not after or "weight" not in given) and lands.get("weight") != before.get("weight") else {})
    if refused := net_weight_refusal({"quantity": given.get("quantity"), **landed}, lands, unit_map,
                                     lambda key: legacy if key in landed else key, before=previous_state):
        raise HTTPException(status_code=422, detail=refused)
    # A merged lot is born keeping what its sources kept: a weight they all hold in one other
    # weight unit, summed (celerp_inventory _plan_merge), is kept as an edit keeps the item's own.
    kept = after if previous_state is None and (kwargs.get("metadata_") or {}).get("merged_from") else previous_state
    # A landed weight is recorded with the sell unit even when its number is the quantity: the
    # event then writes the weight itself, so the old key no longer lands it in grams.
    fill = {k: v for k, v in net_weight_fields(after, unit_map, kept).items() if after.get(k) != v or k in landed}
    if not fill:
        return
    data = dict(kwargs["data"])
    if event_type == "item.updated":
        data["fields_changed"] = {**data["fields_changed"],
                                  **{k: {"old": before.get(k), "new": v} for k, v in fill.items()}}
    elif event_type in NET_WEIGHT_WRITES:
        data.update(fill)
    else:
        data[SEALED_NET_WEIGHT] = fill
    kwargs["data"] = data


def _guard_on_books(kwargs: dict) -> None:
    """Whether retired stock stays on the books follows from the action that retired it
    (projections._keep_on_books); nothing may enter it, an import or a field edit least
    of all."""
    from celerp.accounting_roles import ON_BOOKS_FIELD, refusal

    data = kwargs["data"]
    changed = data.get("fields_changed")
    if (ON_BOOKS_FIELD in data and kwargs["event_type"] not in _ON_BOOKS_WRITERS) or (
            isinstance(changed, dict) and ON_BOOKS_FIELD in changed):
        raise HTTPException(
            status_code=422,
            detail=refusal(
                "inventory.on_books_locked",
                "Whether archived or expired stock stays on the books is set by Archive "
                "and Expire and cannot be entered."),
        )


def _may_take_set_aside(event_type: str, data: dict) -> bool:
    """Whether an item event is held to the goods finalized invoices have set aside
    (auto_je.refuse_stranding_set_aside): every event but a shipment to a customer, the
    one way set-aside goods are meant to leave. A shipment that takes goods another
    invoice set aside moves that invoice's cost with them (auto_je.moved_costs) when both
    invoices have a cost snapshot, and is held to them otherwise (_item_applied). Goods
    sent out on memo are not shipped and are held to it."""
    return event_type != "item.fulfilled" or (data or {}).get("doc_type") == "memo"


# What the customer holds of a lot out on a memo; only the memo changes it (_refuse_held_lot_change).
_HELD_FIELDS = ("quantity", "sell_by", "weight", "weight_unit", "gross_weight", "gross_weight_unit", "location_id",
                "pieces")


@dataclass(frozen=True)
class HeldLotCarve:
    """The grant of the one physical change a memo makes to a lot it holds: a carve
    (split_off_child) lowers the mother by the measures of the child it has just made off it.
    Built only there and passed to emit_event as an argument, never read from a request."""
    lot_id: str
    quantity: float
    weight: float | None
    pieces: float | None


def _held_value(state: dict, field: str):
    if field == "pieces":
        value = state.get("pieces")
        return (state.get("attributes") or {}).get("pieces") if value is None else value
    return state.get(field)


def _carved_by(carve: HeldLotCarve | None, entity_id: str, changed: dict) -> bool:
    """Whether *changed* (field: (before, after)) is exactly the carve *carve* grants on this
    lot: quantity, weight and pieces each lowered by the child's measure, or a measure the
    child has none of becoming unknown, and nothing else."""
    if carve is None or carve.lot_id != entity_id:
        return False
    grants = {"quantity": carve.quantity, "weight": carve.weight, "pieces": carve.pieces}
    for field, (before, after) in changed.items():
        if field not in grants:
            return False
        part = grants[field]
        if part is None:
            if after is not None:
                return False
        elif after is None or abs(to_float(before or 0) - to_float(part) - float(after)) > 1e-9:
            return False
    return True


async def _refuse_held_lot_change(session, entry: LedgerEntry, transition, carve: HeldLotCarve | None) -> None:
    """A lot out on a memo is in the customer's hands: an event that leaves it out on the same
    memo may not change what it physically is or where it is, unless it is that memo's carve."""
    before, after = transition.before, transition.after or {}
    if before is None or before.get("status") != "memo_out" or after.get("status") != "memo_out":
        return
    holder_id = before.get("status_doc_id")
    if not holder_id or after.get("status_doc_id") != holder_id:
        return
    changed = {f: (_held_value(before, f), _held_value(after, f)) for f in _HELD_FIELDS
               if _held_value(before, f) != _held_value(after, f)}
    if not changed or _carved_by(carve, entry.entity_id, changed):
        return
    holder = await session.get(Projection, (entry.company_id, holder_id))
    if holder is None or (holder.state or {}).get("doc_type") != "memo":
        return
    from celerp.accounting_roles import refusal

    sku = str(before.get("sku") or entry.entity_id)
    memo = str(holder.state.get("doc_number") or holder.state.get("ref_id") or holder_id)
    raise HTTPException(status_code=409, detail=refusal(
        "inventory.err_held_by_memo",
        f"Item {sku} is held by memo {memo}. Invoice or return it from that memo before changing its physical stock.",
        sku=sku, memo=memo))


async def _item_applied(session, entry: LedgerEntry, transition, held_lot_carve: HeldLotCarve | None) -> None:
    """Checks and effects of one live item event, on the state its row lock applied it to.

    Births (item.created, item.snapshot) and changes are exclusive. A birth must find no
    item: one that finds an item would overwrite it wholesale, bypassing every check an
    edit carries. Any other change must find one: a change that finds none read an item
    that was removed before it committed (a deleted draft, an undone import) or names
    one that never existed, and writing it would make an item out of the change alone.
    Replay applies events through ProjectionEngine directly and is not affected."""
    from celerp.connectors.outbound_queue import enqueue_item_change
    from celerp.modules.slots import get as get_slot, resolve_handler
    from celerp.services.lot_origin import (
        assert_draft_not_circulated,
        book_draft_boundary,
        book_value_change,
        draft_boundary,
        units_leaving,
        value_boundary,
    )

    if transition.before is None and entry.event_type not in ITEM_BIRTHS:
        raise HTTPException(status_code=404, detail=catalog_refusal("inventory.err_item_not_found"))
    if transition.before is not None and entry.event_type in ITEM_BIRTHS:
        raise HTTPException(status_code=409, detail=catalog_refusal("inventory.err_item_exists"))
    assert_draft_not_circulated(entry.event_type, transition)
    # Modules hold an item to what its lineage may still take (a production run's open
    # output, for one); a handler that cannot be resolved fails the event, never skips it.
    for handler in sorted({c["handler"] for c in get_slot("item_lineage_guard")}):
        await resolve_handler(handler)(session=session, entry=entry, transition=transition)
    await _refuse_out_of_category_attributes(session, entry, transition)
    await _refuse_held_lot_change(session, entry, transition, held_lot_carve)
    if units_leaving(transition.before, transition.after) > 1e-9:
        from celerp.services.auto_je import recognized_cogs, refuse_stranding_set_aside

        shipper = str((entry.data or {}).get("source_doc_id") or "") or None
        if _may_take_set_aside(entry.event_type, entry.data):
            await refuse_stranding_set_aside(
                session, entry.company_id, entry.entity_id, transition.before, transition.after)
        else:
            # A shipping invoice takes the goods it holds itself. Goods another invoice
            # holds move to it with their cost only when both have a cost snapshot
            # (auto_je.moved_costs); goods held by an invoice finalized before snapshots
            # existed, or taken by a shipment with no snapshot, are held to it like any
            # other exit.
            await refuse_stranding_set_aside(
                session, entry.company_id, entry.entity_id, transition.before, transition.after,
                exclude=shipper,
                moves_cost=shipper is not None and await recognized_cogs(session, entry.company_id, shipper) is not None)
    draft_move = await draft_boundary(session, entry, transition)
    if draft_move is not None:
        await book_draft_boundary(session, entry, draft_move)
    value_change = await value_boundary(session, entry, transition)
    if value_change is not None:
        await book_value_change(session, entry, value_change)
    # Durable connector work belongs to the same savepoint as the item event, so a
    # caller that catches a failure here keeps neither. No network I/O occurs here;
    # the worker re-reads current state before sending. ``outbound_queued`` tells
    # the caller the event will reach a connected store.
    entry.outbound_queued = await enqueue_item_change(session, entry, previous_state=transition.before)
    await session.flush()


async def _refuse_out_of_category_attributes(session, entry: LedgerEntry, transition) -> None:
    """The item's category attributes after the write, judged against the attributes it
    held before, or for a new lot those of the lots it was made from (``parent_id`` of a
    split, transform or carve, ``merged_from`` of a merge), so a copy of a lot never
    fails on a value the lot already had (field_schema.refuse_out_of_category_attributes)."""
    from celerp.models.company import Company
    from celerp.services.field_schema import refuse_out_of_category_attributes

    company = await session.get(Company, entry.company_id)
    meta = entry.metadata_ or {}
    sources = [meta.get("parent_id"), *(meta.get("merged_from") or [])]
    held = [((transition.before or {}).get("attributes") or {})]
    for source in filter(None, sources):
        row = await session.get(Projection, (entry.company_id, source))
        if row is not None:
            held.append((row.state or {}).get("attributes") or {})
    refuse_out_of_category_attributes(dict(company.settings or {}) if company else {}, transition.after, held)


async def _check_asset_lines(session, kwargs: dict) -> None:
    """Every write of a document's lines, type or original document, by any writer (the
    document page, an import and its upsert, a conversion, a module), goes through the
    asset-line check with the document as stored and as written."""
    from celerp.services import doc_asset_lines

    data = kwargs.get("data") or {}
    changed = data.get("fields_changed")
    written = ({k: (v or {}).get("new") for k, v in changed.items()} if isinstance(changed, dict) else data)
    if not {"line_items", "doc_type", "original_doc_id"} & written.keys():
        return
    proj = await session.get(Projection, (kwargs.get("company_id"), kwargs.get("entity_id")))
    before = (proj.state or {}) if proj is not None and proj.entity_type == "doc" else {}
    await doc_asset_lines.check_write(session, company_id=kwargs.get("company_id"), user_id=kwargs.get("actor_id"),
                                      doc_id=kwargs.get("entity_id"), doc={**before, **written}, before=before)


async def _doc_applied(session, entry: LedgerEntry, transition) -> None:
    """Every live document event that changes the document, whichever writer sends it
    (finalize, void, unvoid, revert to draft, send, payment, import, an edit, a module), goes
    through the modules' doc_status_guard handlers under the row lock that applied it; raising
    refuses the event. Each handler reads the change it guards (a status, a module's own
    fields) from the transition. A handler that cannot be resolved fails the event, never
    skips it. Replay applies events through ProjectionEngine directly and is not affected."""
    if (transition.before or {}) == transition.after:
        return
    from celerp.modules.slots import get as get_slot, resolve_handler

    for handler in sorted({c["handler"] for c in get_slot("doc_status_guard")}):
        await resolve_handler(handler)(session=session, entry=entry, transition=transition)


# Set while work nobody started by hand runs (unattended): every event it writes is marked so.
_UNATTENDED: ContextVar[bool] = ContextVar("unattended", default=False)


async def unattended(start):
    """Run ``start()`` as work nobody started by hand: each event it writes carries
    ``metadata.automatic``, so it reads as done automatically whichever member's authority it
    ran under. The app starts every module background loop through this. The work is created
    here, at the task's first step, so a task cancelled before then leaves nothing unawaited."""
    token = _UNATTENDED.set(True)
    try:
        return await start()
    finally:
        _UNATTENDED.reset(token)


async def _judge_inbound(session, company_id, found: list[tuple[str, int | None]], origin: str) -> None:
    """An arrival bringing fund keys (peer_lines.inbound_keys): kept as sent while funds are
    off, refused while they are on (peer_lines.refuse_inbound). Read under the company lock, so it never
    interleaves with turning funds on, which checks what unposted records carry (emit_event
    takes the company lock before it calls this)."""
    if found:
        from celerp.services.journal_accounts import funds_enabled, held_fund_ledger

        if funds_enabled(await held_fund_ledger(session, company_id)):
            refuse_inbound(found, origin)


ITEMS_AT_SALE = "items_at_sale"


async def _stamp_items_at_sale(session, kwargs: dict) -> None:
    """An invoice keeps each item's category and attributes as they stood when it was first
    issued (``items_at_sale``), so what it sold reads the same however the item is edited
    later. Only this boundary writes it: a caller's value is dropped, a document that already
    holds one keeps it (a void and unvoid, an edit after issue), and a replay or restore copies
    the stored event without coming here."""
    data = {k: v for k, v in kwargs["data"].items() if k != ITEMS_AT_SALE}
    if isinstance(data.get("fields_changed"), dict) and ITEMS_AT_SALE in data["fields_changed"]:
        data["fields_changed"] = {k: v for k, v in data["fields_changed"].items() if k != ITEMS_AT_SALE}
    kwargs["data"] = data
    previous = await session.get(Projection, (kwargs["company_id"], kwargs["entity_id"]))
    before = (previous.state or {}) if previous is not None else {}
    if ITEMS_AT_SALE in before or (before.get("doc_type") not in (None, "invoice") and "doc_type" not in data):
        return
    after = ProjectionEngine._apply(before, kwargs["event_type"], data)
    if after.get("doc_type") != "invoice" or (after.get("status") or "draft") in ("draft", "void"):
        return
    ids = {li["item_id"] for li in after.get("line_items") or [] if isinstance(li, dict) and li.get("item_id")}
    rows = (await session.execute(select(Projection.entity_id, Projection.state).where(
        Projection.company_id == kwargs["company_id"], Projection.entity_type == "item",
        Projection.entity_id.in_(ids)))).all() if ids else []
    data[ITEMS_AT_SALE] = {eid: {"category": (state or {}).get("category"),
                                 "attributes": (state or {}).get("attributes") or {}} for eid, state in rows}


def _store_numbers_as_read(raw, read):
    """Put in place, in the payload ``raw``, each number the schema read from text (``read``, its
    dump): one reading per number, so every judge after it and the stored event see the figure
    the schema checked ("1,234.56" as 1234.56), never text a Decimal cannot read. Returns the
    value for ``raw``'s place."""
    if isinstance(raw, dict) and isinstance(read, dict):
        for key, value in raw.items():
            if key in read:
                raw[key] = _store_numbers_as_read(value, read[key])
    elif isinstance(raw, list) and isinstance(read, list) and len(raw) == len(read):
        raw[:] = [_store_numbers_as_read(a, b) for a, b in zip(raw, read)]
    elif isinstance(raw, str) and isinstance(read, (int, float)) and not isinstance(read, bool):
        return read
    return raw


async def emit_event(
    session, *, preserve_external_code_conflicts: bool = False,
    memo_draw: MemoDraw | MemoReturn | None = None, held_lot_carve: HeldLotCarve | None = None,
    origin: str | None = None, fund_grant: FundChoiceGrant | None = None, keep_gifts: bool = False,
    books_currency: str | None = None, **kwargs
) -> LedgerEntry:
    # ``origin``: only an arrival writer passes it (peer_lines.ORIGINS), marking the record and
    # the lines it brings; ``fund_grant``: the fund keys this write may set (peer_lines);
    # ``keep_gifts``: the journal's lines carry the gift answers these books gave them (a
    # document's posting, or a copy of posted lines), so the boundary keeps them;
    # ``books_currency``: the books an automatic posting is written on when it reverses a payment
    # on the books that payment kept (None: the company's), the precision the boundary keeps.
    fund_choices_cleared: dict = {}
    # A backup represents a clean point in time: while one is building, pause writes
    # (reads, which never emit, are unaffected) so nothing changes mid-backup.
    from celerp.services.backup_state import is_active as _backup_active
    if _backup_active():
        raise HTTPException(status_code=503, detail=catalog_refusal("error.backup_running"))

    # Work inside a module writes only while its company still uses that module.
    from celerp.services.company_lock import judge_module_writes
    await judge_module_writes(session, kwargs["company_id"])

    # The net-weight record is the seal's own (_seal_net_weight): one a writer hands in is dropped
    # before anything reads the event, so only the seal's fill is judged, applied and stored.
    kwargs["data"].pop(SEALED_NET_WEIGHT, None)
    schema = EVENT_SCHEMA_MAP.get(kwargs["event_type"])
    if schema is None:
        raise ValueError(f"Unknown event_type: {kwargs['event_type']}")

    # A list's write carries the totals it gives the list, whichever path writes it, so a
    # replay (backup restore, rebuild) gives the list the totals it was saved with.
    # Only Documents gives a list its totals, so a list is written only while the company uses it
    # and this process has started it.
    if kwargs["event_type"] in LIST_TOTALLED_EVENTS:
        from celerp.models.company import Company
        from celerp.modules.boundary import require_on

        row = (await session.execute(select(Company.settings).where(Company.id == kwargs["company_id"]))).first()
        require_on(None if row is None else dict(row[0] or {}), "celerp-docs")
        from celerp_docs.doc_projections import with_list_totals

        stored = None
        if kwargs["event_type"] != "list.created":
            proj = await session.get(Projection, (kwargs.get("company_id"), kwargs.get("entity_id")))
            stored = proj.state if proj is not None and proj.entity_type == "list" else None
        kwargs["data"] = with_list_totals(stored, kwargs["event_type"], kwargs["data"])

    _store_numbers_as_read(kwargs["data"], schema(**kwargs["data"]).model_dump())

    # The schema validates a Pydantic-made copy, so any code canonicalization it applies
    # (rfid_epc -> trimmed upper-case, gtin -> validated form) never reaches the raw dict
    # persisted below. Apply the same normalization to the dict that is actually stored, so
    # the stored value equals what the availability check and the partial unique index
    # compare against - otherwise a case-variant identifier is stored raw and never collides.
    _normalize = getattr(schema, "normalize_for_storage", None)
    if _normalize is not None:
        _normalize(kwargs["data"])

    # Every location the event names is one of this company's locations.
    from celerp.services.locations import require_event_locations

    await require_event_locations(
        session, kwargs.get("company_id"), kwargs.get("location_id"), kwargs.get("data")
    )

    # An entry's effect is cancelled at most once, by a void or by one reversal that
    # stands, and never while a standing release names it as backing: one rule for every
    # void and every reversal, whichever path writes it.
    restoring = bool((kwargs.get("metadata_") or {}).get("restores"))
    if not restoring and (kwargs["event_type"] == "acc.journal_entry.voided" or (
            kwargs["event_type"] == "acc.journal_entry.created" and kwargs["data"].get("reverses"))):
        from celerp.services.journal_reversals import require_cancelled_once

        await require_cancelled_once(
            session, kwargs.get("company_id"), kwargs["entity_id"],
            void=kwargs["event_type"] == "acc.journal_entry.voided",
            reverses=kwargs["data"].get("reverses") if kwargs["event_type"] == "acc.journal_entry.created" else None)
        from celerp.services.journal_accounts import check_backing_cancel

        await check_backing_cancel(
            session, kwargs.get("company_id"),
            kwargs["entity_id"] if kwargs["event_type"] == "acc.journal_entry.voided" else kwargs["data"]["reverses"])

    # A movement between funds is never voided, only reversed, and a void of an entry in a
    # locked period is dated to an open day instead of mutating the period: one rule for
    # every void path.
    if kwargs["event_type"] == "acc.journal_entry.voided":
        from celerp.services.journal_accounts import check_fund_void
        from celerp.services.posting_dates import void_reversal

        if not restoring:
            await check_fund_void(session, kwargs.get("company_id"), kwargs["entity_id"])
        await void_reversal(session, kwargs.get("company_id"), kwargs["entity_id"], kwargs["data"])

    # An issued governed document stays as it was issued, and a document of a governed type is
    # issued only through the check before issuing, whichever path writes to it.
    if not restoring and kwargs.get("entity_type") == "doc":
        from celerp.compliance.guard import refuse_issued_change, refuse_unchecked_issue

        proj = await session.get(Projection, (kwargs.get("company_id"), kwargs.get("entity_id")))
        state = proj.state if proj is not None else None
        refuse_issued_change(state, kwargs["event_type"], kwargs.get("data"))
        await refuse_unchecked_issue(
            session, kwargs.get("company_id"), state, kwargs.get("data"), lambda: apply_event(
                copy.deepcopy(state or {}), LedgerEntry(entity_id=kwargs.get("entity_id"), entity_type="doc",
                                                        event_type=kwargs["event_type"], data=kwargs.get("data") or {})))

    # Enforce period lock
    await _check_period_lock(session, kwargs.get("company_id"), kwargs.get("data", {}))

    # A new journal entry holds its company's fund ledger before it locks any other row,
    # and an arrival reads the fund setting, both under the company lock taken here first,
    # so the fund lock keeps its place in the lock order (company, fund ledger, rows).
    if kwargs["event_type"] == "acc.journal_entry.created" or origin is not None:
        from celerp.services.company_lock import lock_company

        await lock_company(session, kwargs["company_id"])
    if kwargs["event_type"] == "acc.journal_entry.created":
        from celerp.services.journal_accounts import held_fund_ledger, hold_movement_actor

        await held_fund_ledger(session, kwargs.get("company_id"), kwargs["entity_id"], kwargs.get("actor_id"))
        await hold_movement_actor(session, kwargs.get("company_id"), kwargs["entity_id"], kwargs.get("actor_id"))

    # A new entry's lines are judged and kept as they will be stored before anything else reads
    # their amounts. An arrival journal carries its origin on the entry and every line first.
    if kwargs["event_type"] == "acc.journal_entry.created":
        from celerp.services.journal_accounts import normalize_journal_entry

        if origin is not None:
            await _judge_inbound(session, kwargs.get("company_id"), journal_inbound_keys(kwargs["data"], fund_grant), origin)
            mark_journal(kwargs["data"], origin)
        await normalize_journal_entry(session, kwargs.get("company_id"), kwargs["data"],
                                      restored=restoring, books_currency=books_currency)

    # Every journal entry change, whoever produced it, is judged against the bank accounts:
    # one that would change what a reconciliation counts, or add a row to a bank whose label
    # and entries disagree, is refused.
    if kwargs["event_type"] in _JOURNAL_CHANGES:
        from celerp.services import journal_accounts

        access = journal_accounts.chart_access()
        if access is not None:
            await access.guard_journal_change(
                session, kwargs.get("company_id"), kwargs["entity_id"], kwargs["event_type"], kwargs["data"])

    # Every journal line, whoever produced it, passes the one account boundary: a line copying one these books posted (``posted_from``, rule V) keeps its own fund keys,
    # and a local user's choice (``fund_grant``, by line number) sets the ones it names.
    if kwargs["event_type"] == "acc.journal_entry.created":
        from celerp.services.journal_accounts import prepare_journal_entry

        await prepare_journal_entry(session, kwargs.get("company_id"), kwargs["data"], restored=restoring,
                                    keep_gifts=keep_gifts, actor_id=kwargs.get("actor_id"),
                                    entity_id=kwargs["entity_id"])

    # Enforce the line rules on every document and List write. Extract the post-change
    # line set by DATA SHAPE so every writer (create, patch, shared_import, update,
    # conversion, import) is covered by one rule, keyed on the entity type rather than
    # an event list:
    #   - every line a write adds must link to a real item of this company (a stale form
    #     or an import can carry the id of an item Undo removed); lines already on the
    #     stored document are carried forward, so an old document stays editable;
    #   - no line a write adds (counted per occurrence) may reference a draft item, and
    #     none on an invoice or memo may reference an item reserved elsewhere or out on a
    #     memo it was not made from, and none may take a lot the record holds for another
    #     of its lines;
    #   - an OUTBOUND document (invoice, memo) never repeats a physical item; the
    #     doc-type scope lives in assert_document_item_uniqueness beside the invariant.
    # Rebuild/replay applies events via apply_event, never emit_event, so historical
    # events are never re-validated.
    if kwargs.get("entity_type") in ("doc", "list"):
        data = kwargs.get("data") or {}
        changed = data.get("fields_changed") if isinstance(data.get("fields_changed"), dict) else {}
        # The fields the write sets, whether it carries them whole or as changes. A payment
        # step (PAYMENT_TRIGGER) sets none of them: its currency is the payment's, kept on it.
        from celerp.services.lot_origin import PAYMENT_TRIGGER

        whole = {} if kwargs.get("event_type", "").startswith(PAYMENT_TRIGGER) else data
        terms = ("line_items", "contact_id", "currency")
        sets = {field: whole[field] for field in terms if field in whole}
        sets.update({field: change["new"] for field, change in changed.items()
                     if field in terms and isinstance(change, dict)
                     and "new" in change})
        line_set = sets.get("line_items") if isinstance(sets.get("line_items"), list) else None
        sets["line_items"] = line_set
        # A document or List is kept only in a recognised currency, whichever writer sets it.
        from celerp.services.currencies import require_currency_code

        require_currency_code(sets.get("currency"))
        # The header fund keys the write sets (peer_lines).
        header = {key: data[key] for key in HEADER_KEYS if key in data}
        header.update({key: change["new"] for key, change in changed.items()
                       if key in HEADER_KEYS and isinstance(change, dict) and "new" in change})
        # The header money inputs the write sets: a change clears the fund choices (peer_lines).
        from celerp_docs.doc_money import DOC_MONEY_INPUTS

        money = {key: data[key] for key in DOC_MONEY_INPUTS if key in data}
        money.update({key: change["new"] for key, change in changed.items()
                      if key in DOC_MONEY_INPUTS and isinstance(change, dict) and "new" in change})
        stored = {}
        if line_set is not None or "contact_id" in sets or "currency" in sets or header or money or origin is not None:
            # The stored record, read only when it is of the same type (the Projection PK
            # is (company_id, entity_id) with no type discriminator).
            proj = await session.get(
                Projection, (kwargs.get("company_id"), kwargs.get("entity_id"))
            )
            same = proj is not None and proj.entity_type == kwargs.get("entity_type")
            stored = (proj.state or {}) if same else {}
            if line_set is not None:
                # Every line carries a stable line id: new lines get one, lines already on
                # the record keep theirs, and a malformed or repeated id is refused.
                normalize_line_ids(line_set, stored.get("line_items"))
            if origin is not None:
                await _judge_inbound(session, kwargs.get("company_id"),
                                     inbound_keys(stored.get("line_items"), line_set, stored, header), origin)
            if line_set is not None:
                # Where a line came from and the fund chosen for it are kept, written only by
                # an arrival or a copy, and changed only as a grant names them.
                judge_line_keys(stored.get("line_items"), line_set, origin=origin, grant=fund_grant)
            if marker := judge_header_keys(stored, header, origin=origin, grant=fund_grant):
                if isinstance(data.get("fields_changed"), dict):
                    data["fields_changed"].update({key: {"old": None, "new": value} for key, value in marker.items()})
                else:
                    data.update(marker)
            # A change to the money of a marked line or of the record clears its fund choices;
            # a revision from outside stores why, until a user chooses again.
            cleared_lines, fund_choices_cleared = keep_fund_choices(stored, line_set, money, source=origin)
            if fund_choices_cleared:
                cleared = {"fund_choice": None, "fund_choice_source": None} if fund_choices_cleared["document"] else {}
                if "reason" in fund_choices_cleared:
                    cleared["fund_choice_reason"] = fund_choices_cleared["reason"]
                if line_set is None:
                    cleared["line_items"] = cleared_lines
                if isinstance(data.get("fields_changed"), dict):
                    data["fields_changed"].update({key: {"old": stored.get(key), "new": value}
                                                   for key, value in cleared.items()})
                else:
                    data.update(cleared)
            # A line drawn from a memo is added only by the draw, leaves only by Back to
            # memo, and keeps what it is and the invoice's customer and currency meanwhile.
            await assert_drawn_lines_authorized(
                session, kwargs.get("company_id"), kwargs.get("entity_id"), stored, sets, memo_draw=memo_draw,
            )
            # A memo line whose goods are on an invoice keeps what was invoiced of it, and the
            # memo its customer, until they come back. Before the held-line rule below, so a
            # partly drawn line is refused with the step that works.
            await assert_memo_draws_kept(session, kwargs.get("company_id"), stored, sets)
        if line_set is not None:
            # A line that holds, shipped or received stock keeps its id, its item and (once
            # shipped or received) its position.
            await assert_protected_lines_kept(
                session, kwargs.get("company_id"), kwargs.get("entity_id"), stored, line_set,
            )
            known = line_id_counts(stored.get("line_items"))
            items = await linked_items(session, kwargs.get("company_id"), line_set, known=known)
            # Prefer the event's own doc_type; otherwise the stored document's. A List has
            # none, so the invoice/memo rules never apply to it.
            doc_type = data.get("doc_type") or stored.get("doc_type")
            legacy_memo = await converted_from_memo(
                session, kwargs.get("company_id"), kwargs.get("entity_id"),
                {"doc_type": doc_type, "source_memo_id": data.get("source_memo_id") or stored.get("source_memo_id")},
            )
            assert_new_references_eligible(
                items, line_set, known=known, doc_type=doc_type, entity_id=kwargs.get("entity_id"),
                source_memo_id=legacy_memo,
            )
            assert_line_holds_respected(
                items, line_set, stored.get("line_items"), entity_id=kwargs.get("entity_id"),
            )
            await assert_document_item_uniqueness(
                session, kwargs.get("company_id"), doc_type, line_set
            )

    if kwargs.get("entity_type") == "doc":
        await _check_asset_lines(session, kwargs)

    if kwargs.get("entity_type") == "doc" and kwargs.get("event_type") in PAYMENT_REMOVAL_EVENTS:
        await _refuse_stripe_payment_removal(session, kwargs)

    if kwargs.get("event_type") in {"shop.sync.enabled", "shop.sync.disabled"}:
        from celerp.connectors.ownership import holds_connector_fence

        # Opting an item in or out races a Shopify connect or disconnect unless the
        # caller holds the Shopify fence, which ranks before the company lock.
        if not holds_connector_fence(session, "shopify"):
            raise RuntimeError(f"{kwargs['event_type']} needs the Shopify connector fence held first")

    # Physical codes (barcode, RFID / EPC) are unique per company among the codes a write
    # INTRODUCES: the item's code set after the event is compared with its set before, so
    # a duplicate already in the data never blocks an unrelated edit. An exact replay is
    # left to the idempotency dedup below. Imports and connectors pass
    # preserve_external_code_conflicts to record the source system's codes as given;
    # the resolver then reports the ambiguity and Doctor lists it.
    previous_item_state = None
    if kwargs.get("entity_type") == "item":
        from copy import deepcopy

        from celerp.services.physical_codes import (
            assert_new_physical_codes_available,
            lock_item_code_namespace,
        )

        key = (kwargs["company_id"], kwargs["entity_id"])
        previous = await session.get(Projection, key, populate_existing=True)
        if previous is not None and previous.entity_type == "item":
            previous_item_state = deepcopy(previous.state or {})
        # A lot's goods cost is never negative, whichever writer sets it. Writers refuse
        # it first in their own response shape; this is the backstop for the rest.
        from celerp.services.goods_cost import (event_goods_costs, lot_label, negative_cost_error,
                                                unknown_flag_error)

        cost_refusal = negative_cost_error(
            lot_label({**(previous_item_state or {}), **kwargs["data"]}, kwargs["entity_id"]),
            *event_goods_costs(kwargs["event_type"], kwargs["data"]),
        ) or unknown_flag_error(kwargs["event_type"], kwargs["data"])
        if cost_refusal:
            raise HTTPException(status_code=422, detail=cost_refusal)
        check_codes = _touches_physical_codes(
            previous_item_state or {}, kwargs["event_type"], kwargs["data"]
        ) and await find_event_by_idempotency(
            session, kwargs["company_id"], kwargs.get("idempotency_key")
        ) is None
        if check_codes:
            await lock_item_code_namespace(session, kwargs["company_id"])
            # Under the lock the check must see the committed row, not the copy the
            # identity map held from before another writer changed it.
            previous = await session.get(Projection, key, populate_existing=True)
            previous_item_state = (
                deepcopy(previous.state or {})
                if previous is not None and previous.entity_type == "item"
                else None
            )
        if check_codes and not preserve_external_code_conflicts:
            after = ProjectionEngine._apply(
                previous_item_state or {}, kwargs["event_type"], kwargs["data"]
            )
            await assert_new_physical_codes_available(
                session, kwargs["company_id"], kwargs["entity_id"], previous_item_state, after
            )

    from celerp.services.company_lock import lock_company

    # The company lock before the row lock the apply takes (company_lock.lock_company), for
    # every record: two writers holding it never interleave, whatever records each takes and
    # in whatever order. A change to an existing lot is also judged under it against the
    # invoices holding the lot (_item_applied).
    await lock_company(session, kwargs["company_id"])
    item = kwargs.get("entity_type") == "item"
    if item:
        # An item's apply can post journal entries (opening stock at the draft boundary, a
        # value change), so its fund ledger is held here, after the company lock and before
        # the row lock, keeping the order company, fund ledger, rows.
        from celerp.services.journal_accounts import held_fund_ledger

        await held_fund_ledger(session, kwargs["company_id"])
        # The item as the last holder of the company lock committed it: a writer that changed
        # it while this one waited for the lock is what the seals below are judged against.
        previous = await session.get(Projection, key, populate_existing=True)
        previous_item_state = (deepcopy(previous.state or {})
                               if previous is not None and previous.entity_type == "item" else None)
        _guard_on_books(kwargs)
        await _seal_net_weight(session, kwargs, previous_item_state)
        await _record_lot_account(session, kwargs, previous_item_state)
        _record_consignor_payable(kwargs, previous_item_state)

    if kwargs.get("entity_type") == "doc":
        await _stamp_items_at_sale(session, kwargs)

    if _UNATTENDED.get():
        kwargs["metadata_"] = {**(kwargs.get("metadata_") or {}), "automatic": True}
    entry = LedgerEntry(**kwargs)

    # The event and its effect on the projection are one SAVEPOINT: a refused projection
    # change (a change to an item that is gone, or one the draft rule refuses on the state
    # its row lock applied it to) takes its ledger row with it, even when the caller
    # catches the refusal and commits the rest of its work. A duplicate-idempotency
    # collision likewise rolls back only this insert, NOT the caller's whole transaction.
    # (A bare session.rollback() here would silently undo everything the caller already
    # emitted, e.g. the doc.finalized event before its auto-JE.)
    savepoint = await session.begin_nested()
    try:
        session.add(entry)
        await session.flush()
    except BaseException as exc:
        await savepoint.rollback()
        if not isinstance(exc, IntegrityError):
            raise
        # Idempotency is per-company, so dedup within this company only.
        row = (
            await session.execute(
                text("SELECT id FROM ledger WHERE company_id = CAST(:cid AS uuid) AND idempotency_key=:k"),
                {"cid": str(kwargs["company_id"]), "k": kwargs["idempotency_key"]},
            )
        ).first()
        if row is None:
            raise
        original = await session.get(LedgerEntry, row[0])
        # Callers that must distinguish a replay from a fresh insert (e.g. to
        # reject a stale form resubmitted with edited values) read this flag
        # instead of inferring from entity ids.
        original.was_deduped = True
        return original
    try:
        transition = await ProjectionEngine.apply_event(session, entry)
        if item:
            await _item_applied(session, entry, transition, held_lot_carve)
        elif entry.entity_type == "doc":
            await _doc_applied(session, entry, transition)
    except BaseException:
        await savepoint.rollback()
        raise
    await savepoint.commit()

    # A fund change open in this session counts every journal event it writes, whichever
    # path writes it (journal_accounts.fund_change_action), and judges them once.
    if entry.event_type in ("acc.journal_entry.created", "acc.journal_entry.voided"):
        from celerp.services.journal_accounts import open_fund_change

        if (action := open_fund_change(session)) is not None:
            stored = await session.get(Projection, (entry.company_id, entry.entity_id))
            action.record(entry.entity_id, entry.event_type, (stored.state if stored is not None else None) or {})

    # Notify listeners (LISTEN/NOTIFY) that an event landed.
    try:
        await session.execute(text("SELECT pg_notify('events', :payload)"), {"payload": str(entry.id)})
    except Exception:
        # Deterministic: do not fail event emission due to notification issues.
        pass

    # The fund choices this write cleared, for the writer to tell the user (peer_lines).
    entry.fund_choices_cleared = fund_choices_cleared
    return entry
