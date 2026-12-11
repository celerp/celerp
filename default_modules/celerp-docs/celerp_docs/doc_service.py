# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT

from celerp.services.money import money_text, money_total, to_decimal, to_float


def _amt(v, currency: str | None) -> float:
    """Quantize a money AMOUNT to currency dp via Decimal — never raw float arithmetic.
    Blank/missing/non-numeric coerces to 0.0 (a bad total must not poison the whole
    run: a raised InvalidOperation would error the record forever and pin the watermark)."""
    from celerp.services.money import round_money, to_stored_float
    try:
        return to_stored_float(round_money(v, currency or ""))
    except (ArithmeticError, ValueError, TypeError):
        return 0.0


def _line_total(li_total, qty: float, unit_price: float, currency: str | None) -> float:
    """Line total from the platform value, else qty*unit_price computed in Decimal."""
    base = li_total if li_total not in (None, "") else to_decimal(qty) * to_decimal(unit_price)
    return _amt(base, currency)


def _source_rate(value, *, invert: bool = False):
    if value in (None, ""):
        return None
    from celerp.services.money import checked_exchange_rate, to_decimal, to_stored_float
    try:
        raw = checked_exchange_rate(value)
        rate = checked_exchange_rate(to_decimal(1) / raw) if invert else raw
    except (ArithmeticError, TypeError, ValueError):
        return None
    return float(rate)


# WooCommerce order statuses whose import issues the invoice, posting revenue and
# drawing stock.
WOOCOMMERCE_ISSUED_STATUSES = frozenset({"processing", "completed"})


# The identity an invoice a sync imports is keyed on, by connector: the prefix, then the
# platform's own id of the record.
SYNCED_INVOICE_KEYS = {"shopify": "shopify:order:", "quickbooks": "quickbooks:invoice:", "xero": "xero:invoice:"}


async def upsert_order_from_shopify(company_id: str, order: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a Shopify order dict.
    Returns "created", "updated", or "noop".

    Idempotency key: shopify:order:{order_id}

    Under a tax authority obligation the order arrives as a draft and is issued the way
    Issue on the document does it; a refused issue keeps the draft and raises IssueRefused.

    Mapping:
      order.name (#1001)      → ref_id
      order.financial_status  → status (paid → closed, else open)
      order.line_items        → line_items (name, quantity, price)
      order.total_price       → total
      order.id                → idempotency_key
    """
    from celerp.db import SessionLocal
    from celerp.services.doc_balance import amount_due
    from celerp.services.money import to_decimal, to_stored_float

    idem_key = f"{SYNCED_INVOICE_KEYS['shopify']}{order['id']}"

    async with SessionLocal() as session:
        ref_id = order.get("name") or f"shopify-{order['id']}"
        financial_status = order.get("financial_status", "pending")
        status = "closed" if financial_status == "paid" else "open"
        currency = order.get("currency")

        line_items = []
        for li in order.get("line_items", []):
            qty = (q if (q := to_float(li.get("quantity"), tolerant=True)) is not None else 1)
            price = (to_float(li.get("price"), tolerant=True) or 0.0)
            line_items.append({
                "name": li.get("title", ""),
                "quantity": qty,
                "unit_price": price,
                "line_total": _line_total(None, qty, price, currency),
            })
        total = _amt(order.get("total_price"), currency)

        data = {
            "doc_type": "invoice",
            "ref_id": ref_id,
            "status": status,
            "line_items": line_items,
            "total": total,
            "currency": currency,
            "shopify_order_id": str(order["id"]),
        }
        data["amount_outstanding"] = 0.0 if status == "closed" else to_stored_float(amount_due(data))
        unpaid = order.get("total_outstanding")
        return await _emit_doc(
            session, company_id, data, idem_key, operation=operation, origin=None, issue="Shopify",
            paid=None if unpaid in (None, "") else amount_due(data) - to_decimal(unpaid),
            refunded=[financial_status, [r.get("id") for r in order.get("refunds") or []]]
            if financial_status in ("refunded", "partially_refunded") or order.get("refunds") else None)


async def _owner_actor(session, cid, shop: str):
    """The company's owner, in whose name a sale ``shop`` made is issued and posted."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from celerp.accounting_roles import Refused
    from celerp.models.accounting import UserCompany

    owner_id = (await session.execute(
        select(UserCompany.user_id).where(
            UserCompany.company_id == cid,
            UserCompany.role == "owner",
        ).order_by(UserCompany.id).limit(1)
    )).scalar_one_or_none()
    if owner_id is None:
        raise Refused("connectors.sale_needs_owner", shop=shop)
    return SimpleNamespace(id=owner_id)


async def invoices_awaiting_issue(company_id: str, connector: str, refused: dict | None = None) -> list[dict]:
    """The attention list of ``connector``'s orders sync: each invoice it imported that is a
    draft nobody issued in a company under a tax authority obligation, or one the accounting
    system issued that nobody has yet recorded as reported or reported. ``refused`` holds, by
    platform id, the refusal an issue tried in this run met."""
    import uuid

    from sqlalchemy import select

    from celerp import connectors as _connectors
    from celerp.accounting_roles import catalog_refusal
    from celerp.compliance import obligation
    from celerp.db import SessionLocal
    from celerp.models.company import Company
    from celerp.models.projections import Projection

    prefix = f"doc:{SYNCED_INVOICE_KEYS[connector]}"
    cid = uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        company = await session.get(Company, cid)
        if company is None or obligation.named(company.settings or {}) is None:
            return []
        rows = (await session.execute(
            select(Projection.entity_id, Projection.state["ref_id"].as_string(),
                   Projection.state["issued_in"].as_string()).where(
                Projection.company_id == cid,
                Projection.entity_type == "doc",
                Projection.entity_id.startswith(prefix, autoescape=True),
                Projection.state["status"].as_string() == "draft",
                # An issue the authority has yet to answer keeps the status, with its legal facts.
                Projection.state["legal_facts"].as_string().is_(None),
            ).order_by(Projection.entity_id)
        )).all()
    return [{
        "id": entity_id[len(prefix):], "label": ref_id or entity_id[len(prefix):], "doc_id": entity_id,
        "reason": (refused or {}).get(entity_id[len(prefix):]) or (
            catalog_refusal("connectors.attention_issued_elsewhere",
                            platform=_connectors.get(issued_in).display_name)
            if issued_in else catalog_refusal("connectors.attention_awaits_issue")),
    } for entity_id, ref_id, issued_in in rows]


def _issued_on(day: str) -> dict:
    """The day an accounting system issued the invoice, as the document's own date; nothing
    when the record states none."""
    return {"issue_date": day} if day else {}


def _as_ordered(state: dict) -> tuple:
    """What an order sells, as a platform's mapping and the invoice both state it."""
    from celerp.services.money import to_decimal

    return (state.get("currency"), to_decimal(state.get("total") or 0), [
        (li.get("name") or "", to_decimal(li.get("quantity") or 0), to_decimal(li.get("unit_price") or 0))
        for li in state.get("line_items") or []])


async def _issued_invoice_change(session, company_id: str, entity_id: str, data: dict, *, paid, paid_on,
                                 refunded, source: str) -> str:
    """A platform's record of an invoice issued under a tax authority obligation, met again.
    The invoice stays as issued. A refund or an order that no longer matches it waits for a
    person (GovernedChange with the signature they reconcile); a payment is recorded."""
    import hashlib
    import json
    import uuid

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.base import GovernedChange
    from celerp.models.projections import Projection
    from celerp.services.doc_balance import amount_due
    from celerp.services.money import to_decimal

    row = await session.get(Projection, (uuid.UUID(str(company_id)), entity_id), populate_existing=True)
    if paid is None:
        paid = amount_due(data) - to_decimal(data.get("amount_outstanding") or 0)
    ordered = _as_ordered(data)
    signature = hashlib.sha256(
        json.dumps([ordered, paid, refunded], default=str, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if refunded:
        raise GovernedChange(catalog_refusal("connectors.attention_issued_refund", service=source),
                             doc_id=entity_id, signature=signature)
    if ordered != _as_ordered(row.state or {}):
        raise GovernedChange(catalog_refusal("connectors.attention_issued_changed", service=source),
                             doc_id=entity_id, signature=signature)
    return await _record_reported_payment(session, company_id, entity_id, paid=paid, paid_on=paid_on,
                                          source=source)


async def _record_reported_payment(session, company_id: str, entity_id: str, *, paid, paid_on: str | None,
                                   source: str) -> str:
    """Bring the payments of an issued invoice up to ``paid``, the amount its platform reports
    paid in all: the difference is one payment through apply_doc_payment, keyed on that amount,
    so a part payment and the rest are two and a record read again is none. A payment that
    cannot be recorded yet (the authority has not answered, no deposit account takes it) raises
    GovernedChange carrying it, for a later run."""
    import uuid

    from fastapi import HTTPException

    from celerp.accounting_roles import catalog_refusal
    from celerp.connectors.base import GovernedChange
    from celerp.models.company import Company
    from celerp.services.business_time import business_today
    from celerp.services.doc_balance import amount_due, outstanding_balance
    from celerp.services.money import to_stored_float
    from celerp_docs.routes import _get_doc, apply_doc_payment
    from celerp_docs.routes_payments import deposit_account, require_online_deposit_account

    cid = uuid.UUID(str(company_id))
    doc = await _get_doc(session, cid, entity_id, for_update=True)
    state = doc.state or {}
    balance = outstanding_balance(state)
    owed = paid - (amount_due(state) - balance) if balance is not None else 0
    if owed <= 0:
        await session.rollback()
        return "noop"
    payment = {"paid": str(paid), "paid_on": paid_on}
    # The platform's record and the amount it reports paid in all name the payment.
    key = f"{entity_id.removeprefix('doc:')}:payment:{format(paid.normalize(), 'f')}"
    if (state.get("legal_facts") or {}).get("issuing"):
        await session.rollback()
        raise GovernedChange(catalog_refusal("connectors.attention_payment_waits", service=source),
                             doc_id=entity_id, payment=payment)
    company = await session.get(Company, cid)
    day = paid_on or business_today((company.settings or {}).get("timezone")).isoformat()
    try:
        bank_code = await deposit_account(session, cid)
        await require_online_deposit_account(session, cid, bank_code)
        actor = await _owner_actor(session, cid, source)
        await apply_doc_payment(
            session, cid, entity_id,
            {"amount": to_stored_float(owed), "payment_date": day, "currency": state.get("currency"),
             "method": source.lower(), "reference": key, "bank_account": bank_code},
            source=source.lower(), actor_id=actor.id, idempotency_key=key, commit=False,
        )
    except HTTPException as refused:
        await session.rollback()
        raise GovernedChange(refused.detail, doc_id=entity_id, payment=payment) from refused
    await session.commit()
    return "updated"


async def record_waiting_payment(company_id: str, source: str, entry: dict) -> None:
    """Record the payment an attention ``entry`` of an orders sync holds (GovernedChange's
    ``payment``), for a run that does not read the order again; raises GovernedChange while it
    still waits."""
    from celerp.db import SessionLocal
    from celerp.services.money import to_decimal

    async with SessionLocal() as session:
        await _record_reported_payment(
            session, company_id, entry["doc_id"], paid=to_decimal(entry["payment"]["paid"]),
            paid_on=entry["payment"].get("paid_on"), source=source)


def _imported_invoice_markers() -> tuple[str, ...]:
    """The state keys naming the platform record an imported invoice came from."""
    from celerp.connectors import all_connectors

    return tuple(c.imported_doc_marker for c in all_connectors() if c.imported_doc_marker)


def _invoice_for_push(entity_id: str, state: dict) -> dict:
    return {
        "entity_id": entity_id,
        "ref_id": state.get("ref_id") or state.get("doc_number"),
        "line_items": state.get("line_items") or [],
        "total": state.get("total"),
        "customer_name": state.get("customer_name"),
        "customer_external_id": state.get("customer_external_id"),
    }


async def list_unsynced_invoices(company_id: str, platform: str) -> list[dict]:
    """Native CelERP invoices that are candidates to push out to `platform`.

    Returns invoices that did NOT originate from an external platform (no
    *_order_id / *_invoice_id marker) and are not yet stamped as pushed to this
    platform ({platform}_invoice_id). The outbound push stamps that id via a
    doc.pushed event (see doc_projections) so a pushed invoice drops off this list
    on the next run and is never created twice.
    """
    import uuid as _uuid
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from sqlalchemy import select

    cid = _uuid.UUID(str(company_id))
    async with SessionLocal() as session:
        rows = (await session.execute(
            select(Projection).where(
                Projection.company_id == cid,
                Projection.entity_type == "doc",
                Projection.state["doc_type"].as_string() == "invoice",
            )
        )).scalars().all()
    markers = _imported_invoice_markers()
    return [
        _invoice_for_push(r.entity_id, st)
        for r in rows
        if not any((st := r.state or {}).get(m) for m in markers)
        and not st.get(f"{platform}_invoice_id")
        and not (platform in {"quickbooks", "xero", "celerp"} and st.get("accounting_sync_excluded"))
    ]


async def invoice_for_push(company_id: str, entity_id: str, platform: str) -> dict | None:
    """One invoice as list_unsynced_invoices returns it, plus `pushed_id` (its
    {platform}_invoice_id, if already pushed) and `imported` (it came from a
    platform). None when there is no such invoice."""
    import uuid as _uuid
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    async with SessionLocal() as session:
        row = await session.get(
            Projection, {"company_id": _uuid.UUID(str(company_id)), "entity_id": entity_id}
        )
    state = (row.state or {}) if row is not None else {}
    if state.get("doc_type") != "invoice":
        return None
    if platform in {"quickbooks", "xero", "celerp"} and state.get("accounting_sync_excluded"):
        return None
    return {
        **_invoice_for_push(row.entity_id, state),
        "pushed_id": state.get(f"{platform}_invoice_id"),
        "imported": any(state.get(m) for m in _imported_invoice_markers()),
    }


async def mark_doc_pushed(
    company_id: str, entity_id: str, platform: str, external_id: str, entity: str = "invoice"
) -> None:
    """Outbound write-back: stamp the external id a platform returned onto the doc, so a
    re-run's list_unsynced_invoices skips it and it is never created on the platform twice.
    Idempotent per (platform, entity, external_id)."""
    from celerp.db import SessionLocal
    from celerp.events.engine import emit_event

    async with SessionLocal() as session:
        await emit_event(
            session, company_id=company_id, entity_id=entity_id, entity_type="doc",
            event_type="doc.pushed",
            data={"platform": platform, "external_id": str(external_id), "entity": entity},
            actor_id=None, location_id=None, source="connector",
            idempotency_key=f"{platform}:pushed:{entity}:{external_id}",
            metadata_={},
        )
        await session.commit()


async def _emit_doc(
    session, company_id: str, data: dict, idem_key: str,
    external_identity: tuple[str, str] | None = None, operation: str | None = None, *, origin: str | None,
    platform: str | None = None, issue: str | None = None,
    paid=None, paid_on: str | None = None, refunded=None,
) -> str:
    # ``paid``, ``paid_on``, ``refunded``: what the platform reports settled when it says more
    # than the mapped balance does (the amount paid in all, the day, what it refunded or
    # credited, None when nothing); they matter only to an invoice issued under a tax authority
    # obligation (``_issued_invoice_change``).
    # ``operation``: the first sync importing the document, recorded on its creation only.
    # ``issue``: the shop whose order is a sale made now, so under a tax authority obligation
    # its draft is issued here; None for an invoice another system already issued.
    # ``platform``: the accounting system an ``accounting_system`` document comes from; its
    # standing fund default, when active, is the document's fund choice at first arrival.
    # connector_upsert keys the projection on idem_key (the unique platform id), NOT the
    # human ref_id/DocNumber — two source invoices can share a DocNumber (QB allows it)
    # and would otherwise collapse into one doc. A changed re-import updates the same doc.
    # Returns "created", "updated", or "noop".
    import uuid

    from fastapi import HTTPException

    from celerp import connectors as _connectors
    from celerp.connectors.base import IssueRefused, first_sync_metadata
    from celerp.events.engine import connector_upsert
    from celerp.models.projections import Projection
    from celerp.services.journal_accounts import hold_fund_ledger
    from celerp.services.peer_lines import connection_default
    from celerp_docs.routes import held_issued_in, write_fund_choices

    default = None
    if origin == "accounting_system":
        await hold_fund_ledger(session, company_id)  # before the document row
        default = await connection_default(session, company_id, origin, platform)
    upsert = dict(
        company_id=company_id, entity_type="doc", event_type="doc.created", idem_key=idem_key,
        external_identity=external_identity, metadata_=first_sync_metadata(operation),
    )
    entity_id = f"doc:{idem_key}"
    try:
        async with session.begin_nested():
            outcome = await connector_upsert(session, data=data, origin=origin, **upsert)
    except HTTPException as refused:
        # The one place a synchronized invoice meets a tax authority obligation; the event
        # engine's refusal decides, so the sync holds no second rule of what is governed.
        key = refused.detail.get("message_key") if isinstance(refused.detail, dict) else None
        if key in ("compliance.issue_issued", "compliance.issue_sending"):
            # Issued here already: that invoice is the legal record, and a later change in
            # the platform never rewrites it. What the platform reports paid is a payment.
            return await _issued_invoice_change(
                session, company_id, entity_id, data, paid=paid, paid_on=paid_on, refunded=refunded,
                source=issue or _connectors.get(platform).display_name)
        if key != "compliance.issue_unchecked":
            raise
        # It would arrive issued without the check before issuing, so it is held as a draft.
        # A shop order is a sale made now, so it is issued. An invoice an accounting system
        # already issued names that system (``issued_in``): it keeps its number and date, and
        # whether the authority has it is a person's to say (finalize_document), since that
        # system may have reported it.
        held = {**data, "status": "draft"} if issue else held_issued_in(data, platform)
        outcome = await connector_upsert(session, data=held, origin=origin, **upsert)
        if issue:
            from celerp_docs.routes import finalize_document

            cid = uuid.UUID(str(company_id))
            actor = await _owner_actor(session, cid, issue)
            try:
                async with session.begin_nested():
                    await finalize_document(entity_id, cid, actor, session, commit=False)
            except HTTPException as unissued:
                await session.commit()
                raise IssueRefused(unissued.detail) from unissued
            outcome = "updated" if outcome == "noop" else outcome
    if outcome == "created" and default is not None:
        row = await session.get(Projection, (uuid.UUID(str(company_id)), entity_id), populate_existing=True)
        await write_fund_choices(session, company_id, entity_id, row.state or {}, actor_id=default.set_by,
                                 idempotency_key=f"{idem_key}:{default.source}", source=default.source,
                                 lines={}, document=default.fund, every=default.fund)
    await session.commit()
    return outcome


def _hashed_number(v) -> float | int:
    """A number as the stored Woo hashes read it since they were first released: to_float(v), which
    reads like float(), and the int 0 for a missing, blank or unreadable value. Frozen: any change
    gives every stored fingerprint and reconciliation signature a new meaning. Never a money figure."""
    try:
        return 0 if v is None or v == "" else to_float(v)
    except (TypeError, ValueError):
        return 0


def _woocommerce_commercial_fingerprint(order: dict) -> str:
    """Stable financial identity of a Woo order, excluding lifecycle status metadata.

    The hash is stored (woocommerce_source_fingerprint) and compared on every later sync, so its
    input keeps the meaning released builds gave it: every number is read by _hashed_number and
    the lines of one product are summed as floats in line order. This is an identity, never a
    figure: summing them exactly would give an unchanged order a new identity after upgrade."""
    import hashlib
    import json

    lines: dict[tuple[str, str, str], dict] = {}
    for li in order.get("line_items", []):
        key = (
            str(li.get("product_id") or ""),
            str(li.get("variation_id") or ""),
            str(li.get("sku") or "").strip().casefold(),
        )
        entry = lines.setdefault(key, {"quantity": 0.0, "total": 0.0, "total_tax": 0.0})
        for field in entry:
            entry[field] += _hashed_number(li.get(field))
    payload = {
        "currency": order.get("currency"),
        "lines": sorted(((*k, *v.values()) for k, v in lines.items())),
        "shipping": sorted(
            (str(x.get("method_id") or ""), str(x.get("method_title") or ""),
             _hashed_number(x.get("total")), _hashed_number(x.get("total_tax")))
            for x in order.get("shipping_lines", [])
        ),
        "fees": sorted(
            (str(x.get("name") or ""), _hashed_number(x.get("total")), _hashed_number(x.get("total_tax")))
            for x in order.get("fee_lines", [])
        ),
        "total_tax": _hashed_number(order.get("total_tax")),
        "total": _hashed_number(order.get("total")),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def woocommerce_reconciliation_signature(order: dict) -> str:
    """Identity of the order state a person reconciles by hand: its commercial
    fingerprint, its status and its refunds. Any later change produces a new
    signature, so the order needs attention again."""
    import hashlib
    import json

    payload = {
        "fingerprint": _woocommerce_commercial_fingerprint(order),
        "status": str(order.get("status") or "").lower(),
        "refunds": sorted(
            (str(r.get("id") or ""), _hashed_number(r.get("total")))
            for r in order.get("refunds") or []
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class WooCommerceReconciliationRequired(ValueError):
    """A WooCommerce order change Celerp will not apply on its own. A person
    reconciles it by hand and marks this ``signature`` reconciled."""

    def __init__(self, message: str, signature: str):
        super().__init__(message)
        self.signature = signature


class WooCommerceReconciliationChanged(ValueError):
    """The order changed since the person reviewed it."""


class WooCommerceNumberHeld(ValueError):
    """A new WooCommerce order whose WOO- number another record holds. Celerp never numbers
    an incoming order on its own, since the holder is often this order imported by hand and
    a second import would book the sale and its stock twice. A person either marks this
    ``signature`` reconciled (the holder is this order) or imports it under ``number_held``'s
    next free number. ``detail`` is the refusal naming the holder and both ways out."""

    def __init__(self, detail: dict, signature: str, number_held: dict):
        super().__init__(detail["message"])
        self.detail = detail
        self.signature = signature
        self.number_held = number_held


async def _woocommerce_order_number(session, cid, order: dict, entity_id: str, existing_state: dict,
                                    take_next: bool) -> str:
    """The number a WooCommerce order is to be stored under, which the writer checks like every
    number Celerp issues (require_number_free). An imported order keeps the number it was stored
    under. A new one takes WOO- plus the store's number; while another record holds it, the
    order is refused (WooCommerceNumberHeld) unless a person asked for it to take the next free
    WOO-<n>-<k>, k from 2."""
    from celerp.accounting_roles import catalog_refusal
    from celerp.models.projections import strip_number
    from celerp_docs.sequences import number_holder

    if existing_state.get("ref_id"):
        return existing_state["ref_id"]
    number = strip_number(f"WOO-{order.get('number') or order.get('id')}")
    holder = await number_holder(session, cid, number, exclude_entity_id=entity_id)
    if holder is None:
        return number
    k = 2
    while await number_holder(session, cid, f"{number}-{k}", exclude_entity_id=entity_id):
        k += 1
    next_number = f"{number}-{k}"
    if take_next:
        return next_number
    raise WooCommerceNumberHeld(
        catalog_refusal("documents.err_woo_number_held", number=number, holder=holder.shown, next=next_number),
        woocommerce_reconciliation_signature(order),
        {"number": number, "holder": holder.shown, "holder_id": holder.entity_id, "next_number": next_number},
    )


async def _lock_woocommerce_order(session, cid, order_id: str) -> None:
    """Serialize every change to one external order (webhook, sync, a person).

    Lock order: the company, then this order, then the WooCommerce link namespace, all
    before any doc or item row, because holding or posting the order may change the
    links of the products it touches."""
    from sqlalchemy import text

    from celerp.services.company_lock import lock_company
    from celerp_inventory.services import lock_external_identity_namespace

    await lock_company(session, cid)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"woocommerce-order:{cid}:{order_id}"},
    )
    await lock_external_identity_namespace(session, cid, "woocommerce")


# The source state of an imported order WooCommerce no longer returns (deleted,
# or moved to the trash). A person reconciles it by hand like any other change.
WOOCOMMERCE_ORDER_GONE = "gone"


async def _set_woocommerce_order_stock_paused(session, cid, doc, paused: bool) -> None:
    """Pause outbound stock sync for the linked products on one order
    (``paused``), or resume it for those no other open reconciliation still
    touches. Paused while a person reconciles a refund, so Celerp stock never
    overwrites a restock the merchant chose in WooCommerce."""
    from celerp.connectors.product_links import (
        external_link_for_state,
        woocommerce_order_anchor_ids,
        woocommerce_products_awaiting_reconciliation,
    )
    from celerp_inventory.services import set_external_link_state
    from celerp.models.projections import Projection

    anchors = await woocommerce_order_anchor_ids(session, cid, doc)
    held = set(anchors) if paused else await woocommerce_products_awaiting_reconciliation(session, cid)
    for anchor_id in anchors:
        anchor = await session.get(Projection, {"company_id": cid, "entity_id": anchor_id})
        want = anchor_id in held
        link = external_link_for_state((anchor.state or {}) if anchor else {}, "woocommerce")
        if link and (link.get("inventory_sync_paused") is True) != want:
            await set_external_link_state(
                session, cid, anchor_id, "woocommerce",
                link_updates={"inventory_sync_paused": want},
                source="connector",
            )


async def _record_woocommerce_hold(
    session, cid, doc, *, reason: str | None, signature: str | None, wc_status: str,
) -> bool:
    """Record on an imported order the change waiting on a person (``reason``,
    None once nothing waits) and the source state under review (``signature``,
    None once nothing is under review). Only a mark for that same signature
    reconciles it, and a mark on the order as missing ends once it is back."""
    import uuid

    from celerp.events.engine import emit_event

    state = doc.state or {}
    wanted = {
        "woocommerce_status": wc_status,
        "woocommerce_reconciliation_required": reason,
        "woocommerce_reconciliation_signature": signature,
    }
    if (
        signature != WOOCOMMERCE_ORDER_GONE
        and state.get("woocommerce_reconciled_signature") == WOOCOMMERCE_ORDER_GONE
    ):
        wanted["woocommerce_reconciled_signature"] = None
    fields = {
        key: {"old": state.get(key), "new": value}
        for key, value in wanted.items()
        if state.get(key) != value
    }
    if fields:
        await emit_event(
            session, company_id=cid, entity_id=doc.entity_id, entity_type="doc",
            event_type="doc.updated", data={"fields_changed": fields},
            actor_id=None, location_id=None, source="connector",
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
    return bool(fields)


async def set_woocommerce_order_reconciled(
    session, company_id: str, order_id: str, *,
    signature: str, reconciled: bool, reason: str | None, actor_id,
) -> None:
    """Record (``reconciled``) or withdraw a person's note that they reconciled
    the WooCommerce order change with this ``signature`` by hand. The import
    leaves the order alone while its source still matches the signature, and
    stock sync resumes for its products once no other open order touches them;
    withdrawing puts ``reason`` back as the order's reconciliation note and
    pauses stock again at once. Raises WooCommerceReconciliationChanged when
    the order now waits on a different change. Caller commits."""
    import uuid

    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection

    cid = uuid.UUID(str(company_id))
    await _lock_woocommerce_order(session, cid, order_id)
    entity_id = f"doc:woocommerce:order:{order_id}"
    doc = await session.get(
        Projection, {"company_id": cid, "entity_id": entity_id},
        with_for_update=True, populate_existing=True,
    )
    if doc is None or doc.entity_type != "doc":
        from celerp.accounting_roles import Refused
        raise Refused("documents.err_woo_order_missing", order_id=order_id)
    state = doc.state or {}
    if state.get("woocommerce_reconciliation_signature") != signature:
        raise WooCommerceReconciliationChanged
    wanted = {
        "woocommerce_reconciled_signature": signature if reconciled else None,
        "woocommerce_reconciliation_required": None if reconciled else reason,
    }
    fields = {
        key: {"old": state.get(key), "new": value}
        for key, value in wanted.items()
        if state.get(key) != value
    }
    if fields:
        await emit_event(
            session, company_id=cid, entity_id=entity_id, entity_type="doc",
            event_type="doc.updated", data={"fields_changed": fields},
            actor_id=actor_id, location_id=None, source="connector_ui",
            idempotency_key=str(uuid.uuid4()), metadata_={},
        )
    await _set_woocommerce_order_stock_paused(
        session, cid, doc, bool(wanted["woocommerce_reconciliation_required"])
    )


def _woocommerce_order_customer(order: dict) -> dict | None:
    customer_id = int(order.get("customer_id") or 0)
    if customer_id <= 0:
        return None
    billing = order.get("billing") or {}
    shipping = order.get("shipping") or {}
    return {
        "id": customer_id,
        "first_name": billing.get("first_name"),
        "last_name": billing.get("last_name"),
        "email": billing.get("email"),
        "phone": billing.get("phone"),
        "billing": billing,
        "shipping": shipping,
    }


async def list_imported_woocommerce_order_ids(company_id: str) -> list[str]:
    """WooCommerce order ids imported as Celerp documents that are not void."""
    import uuid

    from sqlalchemy import func, select

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    prefix = "doc:woocommerce:order:"
    async with SessionLocal() as session:
        entity_ids = (await session.execute(
            select(Projection.entity_id).where(
                Projection.company_id == uuid.UUID(str(company_id)),
                Projection.entity_type == "doc",
                Projection.entity_id.startswith(prefix, autoescape=True),
                func.coalesce(Projection.state["status"].as_string(), "") != "void",
            )
        )).scalars().all()
    return [entity_id[len(prefix):] for entity_id in entity_ids]


async def hold_missing_woocommerce_order(company_id: str, order_id: str) -> dict | None:
    """An imported order WooCommerce no longer returns waits on a person:
    Celerp never voids it on its own. Record the hold on the order and pause
    stock sync for its products, unless a person already reconciled the
    missing order. Returns the order's attention entry, or None when the order
    was never imported or is void."""
    import uuid

    from celerp.db import SessionLocal
    from celerp.models.projections import Projection

    cid = uuid.UUID(str(company_id))
    entity_id = f"doc:woocommerce:order:{order_id}"
    async with SessionLocal() as session:
        await _lock_woocommerce_order(session, cid, order_id)
        doc = await session.get(
            Projection, {"company_id": cid, "entity_id": entity_id},
            with_for_update=True, populate_existing=True,
        )
        if doc is None or doc.entity_type != "doc" or (doc.state or {}).get("status") == "void":
            return None
        state = doc.state or {}
        label = f"Order {state.get('woocommerce_order_number') or order_id}"
        entry = {
            "id": str(order_id),
            "label": label,
            "reason": f"WooCommerce {label} no longer exists in the store; reconcile it by hand",
            "signature": WOOCOMMERCE_ORDER_GONE,
        }
        if state.get("woocommerce_reconciled_signature") == WOOCOMMERCE_ORDER_GONE:
            entry["reconciled"] = True
        else:
            await _set_woocommerce_order_stock_paused(session, cid, doc, True)
            await _record_woocommerce_hold(
                session, cid, doc, reason=entry["reason"],
                signature=WOOCOMMERCE_ORDER_GONE,
                wc_status=state.get("woocommerce_status"),
            )
        await session.commit()
    return entry


async def _notify_goods_taken(session, company_id, moved: list[dict]) -> None:
    """A store order shipped goods another invoice named: say whose and how much of them the
    invoice loses, in the words the Ship action shows, as a notice that stays until read,
    since nobody is at the screen when a store order completes."""
    from celerp.notifications import service as notif_service
    from celerp_docs.doc_constants import OUTCOME_SHOWN, lot_taken_message
    from ui.i18n import t

    title = "notice.store_order_shipped_set_aside.title"
    for m in OUTCOME_SHOWN["taken_from"]({"taken_from": moved}):
        body, params = lot_taken_message(m, 1, t("documents.lot_no_sku", "en"))
        await notif_service.create(
            session, company_id, "documents", t(title, "en"), t(body, "en", **params),
            action_url=f"/docs/{m['doc_id']}", priority="high",
            i18n={"title": title, "body": body, "params": params})


async def upsert_order_from_woocommerce(company_id: str, order: dict, operation: str | None = None, *,
                                        take_next_number: bool = False) -> str:
    """Reconcile one WooCommerce order through Celerp's canonical sales lifecycle.

    Draft source data may be refreshed until issuance. Once finalized, commercial
    fields are immutable: only supported lifecycle progress is applied, and a changed
    source fingerprint fails visibly rather than rewriting posted accounting.
    ``take_next_number`` is a person's choice to import a new order whose number
    another record holds under the next free one (_woocommerce_order_number).
    """
    from sqlalchemy import select

    from celerp.db import SessionLocal
    from celerp.connectors.base import first_sync_metadata
    from celerp.events.engine import connector_upsert, emit_event, find_event_by_idempotency
    from celerp.models.company import Company
    from celerp.models.projections import Projection
    from celerp.services.business_time import business_date_of
    from celerp.services.money import books_currency, to_decimal, to_stored_float
    from celerp.services.pick import consolidate_sales_lots, plan_lot_draws, resolve_pick_method
    from celerp.services.units import is_non_stock_line
    from celerp_inventory.projections import FREE_STOCK, OWN_RESERVED, demand_claim, is_item_available
    from celerp.connectors.product_links import external_link_for_state
    from celerp_inventory.services import (
        external_identity_key,
        load_catalog_family_rows,
        resolve_catalog_anchor_for_item,
        resolve_external_product,
        set_external_link,
        set_external_link_state,
    )

    from fastapi import HTTPException

    from celerp.services.payments import WOOCOMMERCE_DEPOSIT_ACCOUNT_KEY
    from celerp_docs.routes_payments import deposit_account, require_online_deposit_account
    from celerp_docs.sequences import require_number_free
    from celerp_docs.routes import (
        finalize_document,
        _fulfill_lines_impl,
        _held_lots,
        _release_holds,
        _reserve_lines_impl,
        _get_doc,
        apply_doc_payment,
        require_payment_bank_currency,
    )
    from celerp.services.doc_balance import amount_due, outstanding_balance
    from celerp_docs.doc_money import refuse_negative_taxes

    order_id = str(order["id"])
    idem_key = f"woocommerce:order:{order_id}"
    entity_id = f"doc:{idem_key}"
    source_fingerprint = _woocommerce_commercial_fingerprint(order)
    signature = woocommerce_reconciliation_signature(order)
    wc_status = str(order.get("status") or "pending").lower()
    currency = str(order.get("currency") or "").upper() or None
    stock_reduced_statuses = frozenset({"on-hold", "processing", "completed"})
    stock_release_statuses = frozenset({"pending", "cancelled", "failed"})
    manual_reconciliation_statuses = frozenset({"refunded"})
    # A partial refund leaves the status, lines and total unchanged; the
    # refunds list is its only trace. Whether stock came back is the
    # merchant's choice, so any refund is reconciled by a person.
    refund_pending = wc_status not in stock_release_statuses and (
        wc_status in manual_reconciliation_statuses or bool(order.get("refunds"))
    )
    handled_statuses = (
        stock_reduced_statuses
        | stock_release_statuses
        | manual_reconciliation_statuses
    )

    # Registered customers are independent CRM records. Import them first so the
    # document can carry a stable contact link; guest orders still keep snapshots.
    contact_id = None
    customer = _woocommerce_order_customer(order)
    if customer is not None:
        from celerp_contacts.services import upsert_contact_from_woocommerce
        await upsert_contact_from_woocommerce(company_id, customer)
        contact_id = f"contact:woocommerce:customer:{customer['id']}"

    billing = order.get("billing") or {}
    shipping = order.get("shipping") or {}
    from celerp_contacts.services import _woocommerce_address_text
    contact_name = " ".join(
        p for p in (billing.get("first_name"), billing.get("last_name")) if p
    ).strip() or billing.get("email") or f"WooCommerce order {order.get('number') or order_id}"

    async with SessionLocal() as session:
        cid = __import__("uuid").UUID(str(company_id))
        # One external order may arrive simultaneously by webhook, manual sync, and
        # scheduled reconciliation. Serialize its full materialize/post transition.
        await _lock_woocommerce_order(session, cid, order_id)

        existing = await session.get(
            Projection, {"company_id": cid, "entity_id": entity_id}, with_for_update=True
        )
        if existing is not None and existing.entity_type != "doc":
            raise ValueError(f"WooCommerce order identity collides with {existing.entity_type}")

        async def hold_for_reconciliation(reason: str):
            """Pause the order's products, record ``reason`` on the order, and
            stop: a person reconciles the change by hand."""
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _set_woocommerce_order_stock_paused(session, cid, doc, True)
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _record_woocommerce_hold(
                session, cid, doc, reason=reason, signature=signature,
                wc_status=wc_status,
            )
            await session.commit()
            raise WooCommerceReconciliationRequired(reason, signature)

        async def release_resolved_hold() -> bool:
            """Every check passed for the source state a hold was recorded
            for, so it was put right in Celerp (a payment corrected by hand,
            say): clear the hold and resume stock sync for its products."""
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            # An order back in the store (restored from the trash) no longer
            # waits on the missing-order hold either.
            if (doc.state or {}).get("woocommerce_reconciliation_signature") not in (
                signature, WOOCOMMERCE_ORDER_GONE,
            ):
                return False
            await _record_woocommerce_hold(
                session, cid, doc, reason=None, signature=None, wc_status=wc_status,
            )
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            await _set_woocommerce_order_stock_paused(session, cid, doc, False)
            return True

        existing_state = dict(existing.state or {}) if existing is not None else {}
        if existing_state.get("woocommerce_reconciled_signature") == signature:
            # A person reconciled exactly this source state by hand. A hold
            # recorded for a later change the store has since reverted no
            # longer applies: the order is back under the reviewed state.
            if existing_state.get("woocommerce_reconciliation_signature") != signature:
                await _record_woocommerce_hold(
                    session, cid, existing, reason=None, signature=signature,
                    wc_status=wc_status,
                )
                doc = await _get_doc(session, cid, entity_id, for_update=True)
                await _set_woocommerce_order_stock_paused(session, cid, doc, False)
            await session.commit()
            return "noop"
        same_commercial_source = (
            existing is not None
            and existing_state.get("woocommerce_source_fingerprint") == source_fingerprint
        )
        # Any lot the order holds counts, not only the lots its lines bind: a line that
        # holds stock may not be rewritten until the hold is reconciled.
        owns_reserved_stock = (
            existing is not None and not existing_state.get("finalized")
            and bool(await _held_lots(session, cid, entity_id))
        )

        if (
            existing is not None
            and not existing_state.get("finalized")
            and not same_commercial_source
            and owns_reserved_stock
            and wc_status not in stock_release_statuses
            and not refund_pending
        ):
            await hold_for_reconciliation(
                f"WooCommerce order {order.get('number') or order_id} changed after "
                "stock was reserved; manual reconciliation is required"
            )

        if existing is not None and existing_state.get("finalized"):
            if (existing.state or {}).get("woocommerce_source_fingerprint") != source_fingerprint:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} changed after "
                    "the Celerp invoice was issued; manual reconciliation is required"
                )
            if wc_status not in handled_statuses:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} moved to "
                    f"{wc_status!r} after issuance; manual reconciliation is required"
                )
            outcome = "noop"
        elif existing is not None and (
            wc_status in stock_release_statuses
            or refund_pending
            or (same_commercial_source and owns_reserved_stock)
        ):
            # Preserve the exact physical line bindings already chosen for this draft.
            # Rebuilding them from current availability can orphan this order's
            # reserved split child during a status-only transition.
            outcome = "noop"
        else:
            company = await session.get(Company, cid)
            company_settings = dict(company.settings or {}) if company else {}
            if not currency:
                currency = str(company_settings.get("currency") or "USD").upper()

            # Coalesce repeated source lines for one external product identity. Celerp
            # intentionally forbids binding the same physical item to two invoice lines.
            grouped: dict[tuple[str, str, str], dict] = {}
            for li in order.get("line_items", []):
                key = (
                    str(li.get("product_id") or ""),
                    str(li.get("variation_id") or ""),
                    str(li.get("sku") or "").strip().casefold(),
                )
                entry = grouped.setdefault(key, {
                    "product_id": li.get("product_id"),
                    "variation_id": li.get("variation_id"),
                    "sku": str(li.get("sku") or "").strip(),
                    "name": li.get("name") or "",
                    "quantity": [],
                    "total": [],
                })
                for field in ("quantity", "total"):
                    entry[field].append(to_decimal(li.get(field), tolerant=True) or 0)

            line_items: list[dict] = []
            product_totals: list[float] = []
            resolved_skus: set[str] = set()
            for source_line in grouped.values():
                product_id = str(source_line.get("product_id") or "")
                variation_id = str(source_line.get("variation_id") or "") or None
                source_sku = str(source_line.get("sku") or "").strip()

                # Woo can contain custom/free-text order lines with neither a product
                # identity nor SKU. They are valid non-stock revenue lines. Any line
                # that does claim product/SKU identity must resolve or fail closed.
                if not product_id and not source_sku:
                    qty = to_float(money_total(source_line["quantity"]))
                    if qty <= 0:
                        raise ValueError(
                            f"WooCommerce order line {source_line.get('name')!r} "
                            f"has non-positive quantity {qty}"
                        )
                    line_total = _amt(money_total(source_line["total"]), currency)
                    product_totals.append(line_total)
                    line_items.append({
                        "name": source_line.get("name") or "WooCommerce item",
                        "quantity": qty,
                        "unit_price": line_total / qty,
                        "line_total": line_total,
                    })
                    continue

                anchor = await resolve_external_product(
                    session, cid, "woocommerce", product_id, variation_id,
                    sku=source_sku or None,
                )
                if anchor is None:
                    identity = (
                        f"WooCommerce product {product_id}"
                        + (f" variation {variation_id}" if variation_id else "")
                        if product_id else f"WooCommerce SKU {source_sku!r}"
                    )
                    raise ValueError(
                        f"{identity} does not resolve to a Celerp catalog product"
                    )
                anchor = await resolve_catalog_anchor_for_item(
                    session, cid, anchor.entity_id
                )
                anchor_state = dict(anchor.state or {})
                link = external_link_for_state(anchor_state, "woocommerce")
                if product_id and not link:
                    await set_external_link(
                        session, cid, anchor.entity_id, "woocommerce",
                        {
                            "product_id": product_id,
                            **({"variation_id": variation_id} if variation_id else {}),
                            "sync_enabled": True,
                            "remote_deleted": False,
                            "manage_stock": None,
                        },
                        expected_sku=source_sku,
                        require_unlinked=True,
                        source="connector",
                    )

                sku = str(anchor_state.get("sku") or source_sku).strip()
                if not sku:
                    raise ValueError(f"WooCommerce product {product_id} resolves to an item without a SKU")
                sku_key = sku.casefold()
                if sku_key in resolved_skus:
                    raise ValueError(
                        f"Multiple WooCommerce product identities resolve to Celerp SKU {sku!r}; "
                        "manual reconciliation is required"
                    )
                resolved_skus.add(sku_key)
                qty = to_float(money_total(source_line["quantity"]))
                if qty <= 0:
                    raise ValueError(f"WooCommerce order line {sku} has non-positive quantity {qty}")
                line_total = _amt(money_total(source_line["total"]), currency)
                product_totals.append(line_total)

                unit_price = line_total / qty
                line_name = source_line.get("name") or anchor_state.get("name") or sku
                if is_non_stock_line(anchor_state.get("inventory_type"), anchor_state.get("sell_by")):
                    line_items.append({
                        "item_id": anchor.entity_id,
                        "sku": sku,
                        "name": line_name,
                        "quantity": qty,
                        "unit_price": unit_price,
                        "line_total": line_total,
                        "sell_by": anchor_state.get("sell_by"),
                    })
                else:
                    if wc_status not in stock_reduced_statuses:
                        # Woo has not reduced stock for this status. Keep the
                        # commercial line unbound; a later stock-reduced status
                        # rebuilds the draft against then-current sellable stock.
                        # The catalog product is recorded so the order still
                        # names the products it touches without claiming a unit.
                        line_items.append({
                            "catalog_item_id": anchor.entity_id,
                            "sku": sku,
                            "name": line_name,
                            "quantity": qty,
                            "unit_price": unit_price,
                            "line_total": line_total,
                            "sell_by": anchor_state.get("sell_by"),
                        })
                        continue
                    family: list[dict] = []
                    for row in await load_catalog_family_rows(session, cid, anchor):
                        st = row.state or {}
                        if not is_item_available(st) or float(st.get("quantity") or 0) <= 0:
                            continue
                        family.append({
                            **st,
                            "entity_id": row.entity_id,
                            "id": row.entity_id,
                            "created_at": row.created_at.isoformat() if row.created_at else "",
                            "updated_at": row.updated_at.isoformat() if row.updated_at else "",
                        })
                    if not family and link.get("manage_stock") in (False, "parent"):
                        line_items.append({
                            "catalog_item_id": anchor.entity_id,
                            "sku": sku,
                            "name": line_name,
                            "quantity": qty,
                            "unit_price": unit_price,
                            "line_total": line_total,
                            "sell_by": anchor_state.get("sell_by"),
                        })
                        continue
                    options = consolidate_sales_lots(family, company_settings) if family else []
                    if len(options) != 1:
                        raise ValueError(
                            f"WooCommerce SKU {sku!r} does not resolve to one automatic "
                            "sellable inventory choice"
                        )
                    representative_id = options[0].get("entity_id") or options[0].get("id")
                    primary = next(
                        (item for item in family
                         if (item.get("entity_id") or item.get("id")) == representative_id),
                        None,
                    )
                    if primary is None:
                        raise ValueError(f"WooCommerce SKU {sku!r} has no sellable inventory")
                    method = resolve_pick_method(primary, company_settings)
                    draws, short_qty = plan_lot_draws(
                        primary,
                        qty,
                        [
                            item for item in family
                            if (item.get("entity_id") or item.get("id")) != representative_id
                        ],
                        method,
                    )
                    if short_qty > 1e-9:
                        available_qty = qty - short_qty
                        raise ValueError(
                            f"WooCommerce SKU {sku!r} requires {qty:g}, but only "
                            f"{available_qty:g} is sellable"
                        )

                    remaining_total = line_total
                    for index, (lot, take_qty, _is_full) in enumerate(draws):
                        is_last = index == len(draws) - 1
                        draw_total = (
                            remaining_total
                            if is_last
                            else _amt(unit_price * float(take_qty), currency)
                        )
                        remaining_total = _amt(
                            to_decimal(remaining_total) - to_decimal(draw_total),
                            currency,
                        )
                        line_items.append({
                            "item_id": lot.get("entity_id") or lot.get("id"),
                            "sku": sku,
                            "name": line_name,
                            "quantity": float(take_qty),
                            "unit_price": unit_price,
                            "line_total": draw_total,
                            "sell_by": lot.get("sell_by") or anchor_state.get("sell_by"),
                        })

            fee_totals: list[float] = []
            for fee in order.get("fee_lines", []):
                amount = _amt(fee.get("total"), currency)
                fee_totals.append(amount)
                line_items.append({
                    "name": fee.get("name") or "WooCommerce fee",
                    "quantity": 1,
                    "unit_price": amount,
                    "line_total": amount,
                })

            shipping_total = _amt(
                money_total(x.get("total") for x in order.get("shipping_lines", [])),
                currency,
            )
            tax_total = _amt(order.get("total_tax"), currency)
            subtotal = _amt(money_total([*product_totals, *fee_totals]), currency)
            total = _amt(order.get("total"), currency)
            mapped_total = _amt(money_total((subtotal, shipping_total, tax_total)), currency)
            if mapped_total != total:
                raise ValueError(
                    f"WooCommerce order {order.get('number') or order_id} total {total:g} "
                    f"does not reconcile to mapped subtotal/tax/shipping {mapped_total:g}"
                )

            ref_id = await require_number_free(session, cid, await _woocommerce_order_number(
                session, cid, order, entity_id, existing_state, take_next_number), exclude_entity_id=entity_id)
            data = {
                "doc_type": "invoice",
                "ref_id": ref_id,
                "status": "draft",
                "line_items": line_items,
                "subtotal": subtotal,
                "tax": tax_total,
                "shipping": shipping_total,
                "discount": 0.0,
                "total": total,
                "amount_paid": 0.0,
                "currency": currency,
                "issue_date": str(order.get("date_created") or "")[:10] or business_date_of(None, company_settings.get("timezone")),
                "contact_id": contact_id,
                "contact_name": contact_name,
                "contact_email": billing.get("email"),
                "contact_phone": billing.get("phone"),
                "contact_billing_address": _woocommerce_address_text(billing),
                "contact_shipping_address": _woocommerce_address_text(shipping)
                    or _woocommerce_address_text(billing),
                "woocommerce_order_id": order_id,
                "woocommerce_order_number": str(order.get("number") or order_id),
                "woocommerce_status": wc_status,
                "woocommerce_source_fingerprint": source_fingerprint,
                "woocommerce_transaction_id": order.get("transaction_id"),
            }
            refuse_negative_taxes(data)
            data["amount_outstanding"] = to_stored_float(amount_due(data))
            outcome = await connector_upsert(
                session, company_id=cid, entity_type="doc",
                event_type="doc.created", idem_key=idem_key, data=data,
                metadata_=first_sync_metadata(operation), origin=None,
            )
            existing = await session.get(
                Projection,
                {"company_id": cid, "entity_id": entity_id},
                with_for_update=True,
                populate_existing=True,
            )

        if wc_status not in handled_statuses:
            await session.commit()
            return outcome

        actor = await _owner_actor(session, cid, "WooCommerce")
        owner_id = actor.id

        doc = await _get_doc(session, cid, entity_id, for_update=True)
        changed = outcome != "noop"
        if refund_pending:
            # WooCommerce does not automatically restore stock merely because an
            # order is refunded. Whether the merchant restocked the refund is an
            # explicit refund choice, so keep Celerp inventory and accounting
            # unchanged and stop outbound stock from overwriting that decision.
            refund_state = "is refunded" if wc_status == "refunded" else "has a refund"
            await hold_for_reconciliation(
                f"WooCommerce order {order.get('number') or order_id} {refund_state}; "
                "manual financial/inventory reconciliation is required"
            )

        if wc_status in WOOCOMMERCE_ISSUED_STATUSES and not doc.state.get("finalized"):
            await finalize_document(entity_id, cid, actor, session, commit=False)
            changed = True
            doc = await _get_doc(session, cid, entity_id, for_update=True)

        stock_lines: list[int] = []
        fulfill_lines: list[int] = []
        for idx, li in enumerate(doc.state.get("line_items", [])):
            item_id = li.get("item_id") or li.get("entity_id")
            if not item_id:
                continue
            item = await session.get(Projection, {"company_id": cid, "entity_id": item_id})
            if item is None:
                raise ValueError(f"Invoice line item {item_id} no longer exists")
            st = item.state or {}
            non_stock = is_non_stock_line(st.get("inventory_type"), st.get("sell_by"))
            if non_stock:
                if wc_status == "completed":
                    fulfill_lines.append(idx)
                continue
            item_status = str(st.get("status") or "")
            owner_doc = st.get("status_doc_id")
            claim = demand_claim(st, entity_id)
            if wc_status in {"on-hold", "processing"}:
                if claim in (FREE_STOCK, OWN_RESERVED):
                    # A line this order already holds is reserved again too, so it holds
                    # exactly its current quantity.
                    stock_lines.append(idx)
                elif item_status == "sold" and owner_doc == entity_id:
                    pass
                else:
                    raise ValueError(
                        f"Cannot reserve WooCommerce SKU {st.get('sku') or item_id}: "
                        f"inventory is {item_status!r}"
                    )
            elif wc_status == "completed":
                if claim is not None:
                    fulfill_lines.append(idx)
                elif item_status == "sold" and owner_doc == entity_id:
                    pass
                else:
                    raise ValueError(
                        f"Cannot fulfill WooCommerce SKU {st.get('sku') or item_id}: "
                        f"inventory is {item_status!r}"
                    )

        if wc_status in {"on-hold", "processing"} and stock_lines:
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            moved = await _reserve_lines_impl(
                doc, entity_id, "reserved", stock_lines, actor, session, may_acquire=True, commit=False
            )
            changed = changed or bool(moved["reserved"] or moved["released"])
        elif wc_status == "completed" and fulfill_lines:
            shipped = await _fulfill_lines_impl(entity_id, fulfill_lines, cid, actor, session, commit=False)
            await _notify_goods_taken(session, cid, shipped["taken_from"])
            changed = True

        if wc_status in stock_release_statuses:
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            sold_items: list[Projection] = []
            for li in doc.state.get("line_items", []):
                item_id = li.get("item_id") or li.get("entity_id")
                if not item_id:
                    continue
                item = await session.get(Projection, {"company_id": cid, "entity_id": item_id})
                if item is None:
                    continue
                st = item.state or {}
                if st.get("status") == "sold" and st.get("status_doc_id") == entity_id:
                    sold_items.append(item)
            if await _release_holds(session, company_id=cid, uid=actor.id, owner=doc):
                changed = True
            for sold in sold_items:
                try:
                    anchor = await resolve_catalog_anchor_for_item(session, cid, sold.entity_id)
                    link = external_link_for_state(
                        anchor.state or {}, "woocommerce"
                    )
                    if link:
                        await set_external_link_state(
                            session, cid, anchor.entity_id, "woocommerce",
                            link_updates={"inventory_sync_paused": True},
                            expected_identity=external_identity_key(
                                "woocommerce", link
                            ),
                            source="connector",
                        )
                except ValueError:
                    pass
            doc = await _get_doc(session, cid, entity_id, for_update=True)
            needs_manual = bool(
                doc.state.get("finalized")
                or sold_items
                or to_float(doc.state.get("amount_paid") or 0) > 0
            )
            reason = (
                f"WooCommerce order {order.get('number') or order_id} is {wc_status}; "
                "manual financial/fulfillment reconciliation is required"
                if needs_manual else None
            )
            if await _record_woocommerce_hold(
                session, cid, doc, reason=reason,
                signature=signature if reason else None, wc_status=wc_status,
            ):
                changed = True
            await session.commit()
            if needs_manual:
                raise WooCommerceReconciliationRequired(reason, signature)
            if outcome == "created":
                return "created"
            return "updated" if changed else outcome

        doc = await _get_doc(session, cid, entity_id, for_update=True)
        if (
            wc_status in WOOCOMMERCE_ISSUED_STATUSES
            and order.get("date_paid")
            and (outstanding_balance(doc.state) or 0) > 0
        ):
            if await find_event_by_idempotency(session, cid, f"{idem_key}:payment") is not None:
                # WooCommerce's payment was already recorded once; a balance
                # showing again means a person changed the payments since.
                # Posting again would override that, so it goes to a person.
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} is paid but its "
                    "invoice has a balance again after a payment change; manual "
                    "financial reconciliation is required"
                )
            # The payment goes to the deposit account only while it can take online
            # payments in the order's currency; otherwise the order stays unpaid and
            # waits for a person.
            bank_code = await deposit_account(session, cid, override_key=WOOCOMMERCE_DEPOSIT_ACCOUNT_KEY)
            try:
                await require_online_deposit_account(session, cid, bank_code)
                company = await session.get(Company, cid)
                await require_payment_bank_currency(
                    session, cid, bank_code, doc.state.get("currency"),
                    books_currency(company.settings or {}))
            except HTTPException as refused:
                await hold_for_reconciliation(
                    f"WooCommerce order {order.get('number') or order_id} is paid but its "
                    f"payment cannot be recorded to account {bank_code}. {refused.detail}"
                )
            payment_date = str(order.get("date_paid"))[:10]
            await apply_doc_payment(
                session, cid, entity_id,
                {
                    "amount": money_text(outstanding_balance(doc.state), doc.state.get("currency")),
                    "payment_date": payment_date,
                    "currency": doc.state.get("currency"),
                    "method": order.get("payment_method") or "woocommerce",
                    "reference": order.get("transaction_id") or f"woocommerce-order-{order_id}",
                    "bank_account": bank_code,
                },
                source="woocommerce",
                actor_id=owner_id,
                idempotency_key=f"{idem_key}:payment",
                commit=False,
            )
            changed = True

        current_status = str((doc.state or {}).get("woocommerce_status") or "")
        if current_status != wc_status:
            fields = {"woocommerce_status": {"old": current_status, "new": wc_status}}
            if order.get("transaction_id") != (doc.state or {}).get("woocommerce_transaction_id"):
                fields["woocommerce_transaction_id"] = {
                    "old": (doc.state or {}).get("woocommerce_transaction_id"),
                    "new": order.get("transaction_id"),
                }
            await emit_event(
                session, company_id=cid, entity_id=entity_id, entity_type="doc",
                event_type="doc.updated", data={"fields_changed": fields},
                actor_id=owner_id, location_id=None, source="connector",
                idempotency_key=f"{idem_key}:status:{wc_status}", metadata_={},
            )
            changed = True

        if await release_resolved_hold():
            changed = True
        await session.commit()
        if outcome == "created":
            return "created"
        return "updated" if changed else "noop"


async def upsert_invoice_from_quickbooks(company_id: str, invoice: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a QuickBooks Invoice dict.
    Returns "created", "updated", or "noop".

    Idempotency key: quickbooks:invoice:{Id}

    Mapping:
      Invoice.DocNumber               -> ref_id
      Invoice.TxnDate                 -> issue_date
      Invoice.Balance (0)             -> closed, else open
      Invoice.Line[SalesItemLineDetail] -> line_items
      Invoice.TotalAmt                -> total
      Invoice.Balance                 -> amount_outstanding
    """
    from celerp.db import SessionLocal

    idem_key = f"{SYNCED_INVOICE_KEYS['quickbooks']}{invoice['Id']}"

    async with SessionLocal() as session:
        ref_id = str(invoice.get("DocNumber") or f"quickbooks-{invoice['Id']}")
        currency = (invoice.get("CurrencyRef") or {}).get("value")
        balance = _amt(invoice.get("Balance"), currency)
        status = "closed" if balance == 0 else "open"

        line_items = []
        for line in invoice.get("Line", []):
            if line.get("DetailType") != "SalesItemLineDetail":
                continue  # skip subtotal/discount/other detail rows
            detail = line.get("SalesItemLineDetail") or {}
            qty = (q if (q := to_float(detail.get("Qty"), tolerant=True)) is not None else 1)
            unit_price = (to_float(detail.get("UnitPrice"), tolerant=True) or 0.0)
            line_total = _line_total(line.get("Amount"), qty, unit_price, currency)
            line_items.append({
                "name": line.get("Description", ""),
                "quantity": qty,
                "unit_price": unit_price,
                "line_total": line_total,
            })
        total = _amt(invoice.get("TotalAmt"), currency)

        data = {
            "doc_type": "invoice",
            "ref_id": ref_id,
            **_issued_on(str(invoice.get("TxnDate") or "")[:10]),
            "status": status,
            "line_items": line_items,
            "total": total,
            "amount_outstanding": balance,
            "currency": currency,
            "conversion_rate": _source_rate(invoice.get("ExchangeRate")),
            "quickbooks_invoice_id": str(invoice["Id"]),
        }
        # An invoice Celerp pushed carries this id already; the import leaves it as is.
        return await _emit_doc(
            session, company_id, data, idem_key,
            external_identity=("quickbooks_invoice_id", str(invoice["Id"])), operation=operation,
            origin="accounting_system", platform="quickbooks",
        )


async def upsert_invoice_from_xero(company_id: str, invoice: dict, operation: str | None = None) -> str:
    """
    Create/update a doc (invoice) from a Xero Invoice dict (ACCREC).
    Returns "created", "updated", or "noop".

    Idempotency key: xero:invoice:{InvoiceID}

    Mapping:
      Invoice.InvoiceNumber   -> ref_id
      Invoice.Status (PAID)   -> closed, else open
      Invoice.LineItems       -> line_items
      Invoice.Total           -> total
      Invoice.AmountDue       -> amount_outstanding
    """
    from celerp.db import SessionLocal

    def _xero_day(value) -> str:
        from celerp.connectors.xero import _xero_when

        when = _xero_when(value)
        return when.date().isoformat() if when else ""

    idem_key = f"{SYNCED_INVOICE_KEYS['xero']}{invoice['InvoiceID']}"

    async with SessionLocal() as session:
        ref_id = str(invoice.get("InvoiceNumber") or f"xero-{invoice['InvoiceID']}")
        currency = invoice.get("CurrencyCode")
        status = "closed" if invoice.get("Status") == "PAID" else "open"

        line_items = []
        for li in invoice.get("LineItems", []):
            qty = (q if (q := to_float(li.get("Quantity"), tolerant=True)) is not None else 1)
            unit_price = (to_float(li.get("UnitAmount"), tolerant=True) or 0.0)
            line_total = _line_total(li.get("LineAmount"), qty, unit_price, currency)
            line_items.append({
                "name": li.get("Description", ""),
                "quantity": qty,
                "unit_price": unit_price,
                "line_total": line_total,
            })
        total = _amt(invoice.get("Total"), currency)
        due = to_decimal(invoice.get("AmountDue"), tolerant=True)
        amount_due = _amt(due if due is not None else (total if status == "open" else 0.0), currency)

        data = {
            "doc_type": "invoice",
            "ref_id": ref_id,
            **_issued_on(_xero_day(invoice.get("DateString") or invoice.get("Date"))),
            "status": status,
            "line_items": line_items,
            "total": total,
            "amount_outstanding": amount_due,
            "currency": currency,
            "conversion_rate": _source_rate(invoice.get("CurrencyRate"), invert=True),
            "xero_invoice_id": str(invoice["InvoiceID"]),
        }
        # An invoice Celerp pushed carries this id already; the import leaves it as is.
        return await _emit_doc(
            session, company_id, data, idem_key,
            external_identity=("xero_invoice_id", str(invoice["InvoiceID"])), operation=operation,
            origin="accounting_system", platform="xero", refunded=_f(invoice.get("AmountCredited")) or None,
        )
