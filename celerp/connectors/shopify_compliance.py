# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests, delivered by Celerp Connect as ``shopify.compliance``.

A customer request names the customer by Shopify id or, failing that, by email. It applies
to every company holding a contact imported for the customer (a data request also to every
company holding an imported order it names), whether or not it is linked
to Shopify now (Shopify ids are unique across stores, so the imported record proves the
store; an email is not, so a request naming only an email applies to the contacts imported
from the requesting store). customers/data_request tells the company, naming no one, that the store's customer
asked for their data, and links to a download of what it holds for them (customer_export):
the contacts the customer was imported as and the imported orders the request names.
customers/redact anonymizes the contacts. An imported order holds no customer details (its
reference, lines, totals, currency and status), so it stays in the books as it is. shop/redact
is for an ended store link: a company's Shopify connection is removed only when the relay
links this install to no store now, so a connection to another store, or to the same store
installed again, stays. The contacts imported from the ended store are anonymized in every
company that holds them, linked to Shopify now or not (_erase_store_customers); the other
imported records stay in the books. Each is safe to receive
again, so a delivery acknowledged late is handled once in effect."""
from __future__ import annotations

import json
import uuid
from urllib.parse import urlencode

import sqlalchemy as sa

from celerp.connectors import upsert
from celerp.connectors.shopify import (
    CUSTOMER_PLACE, SETTINGS_PAGE, SHOPIFY_STORE, ShopifyConnector, anonymized_customer, customer_key,
    order_key, shop_key)
from celerp.modules.boundary import ModuleRefused

SHOPIFY = ShopifyConnector.name
CUSTOMER_TOPICS = ("customers/data_request", "customers/redact")


def _import_key():
    from celerp.models.projections import Projection
    from ui.components.operation_key import FIELD
    return Projection.state[FIELD].as_string()


async def _holding(named) -> dict[str, list[str]]:
    """By company, the Shopify ids of the customers whose imported contacts match ``named``,
    linked to Shopify now or not. Read from the records alone, so Contacts need not be
    running to find them."""
    from celerp.db import SessionLocal
    from celerp.importers.schema import CIFEntityType
    from celerp.models.projections import Projection
    key = _import_key()
    held: dict[str, set[str]] = {}
    async with SessionLocal() as session:
        for cid, k in (await session.execute(sa.select(Projection.company_id, key).distinct().where(
                Projection.entity_type == CIFEntityType.CONTACT.value, named))).all():
            held.setdefault(str(cid), set()).add(k[len(customer_key("")):])
    return {cid: sorted(ids) for cid, ids in sorted(held.items())}


def _store():
    """The store a contact was imported from, in shop_key form."""
    from celerp.models.projections import Projection
    return Projection.state[("attributes", SHOPIFY_STORE)].as_string()


def _imported():
    """The records imported for a Shopify customer, whichever store it is of."""
    return _import_key().startswith(customer_key(""), autoescape=True)


def _imported_with_email(email: str):
    """The contacts imported for a Shopify customer with this email, in any letter case."""
    from celerp.models.projections import Projection
    return sa.and_(_imported(),
                   sa.func.lower(Projection.state["email"].as_string()) == email.strip().lower())


async def _holding_companies(customer: dict, shop: str, orders=()) -> dict[str, list[str]]:
    """By company, the Shopify ids of the customers a request names that the company holds a
    contact imported for (_holding): the request's customer id (unique across stores), or when
    it gives none, every customer imported from the requesting ``shop`` with its email in any
    letter case. An email is not unique across stores, so a contact imported from another
    store, or with no store recorded (an import from before stores were recorded, recorded at
    its next customer pull), is not the requesting store's customer. A company holding an
    imported order among ``orders`` (Shopify order ids are unique across stores) holds data for
    the request too, with no contact when it imported none."""
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    key = _import_key()
    held: dict[str, list[str]] = {}
    if customer.get("id") is not None:
        held = await _holding(key == customer_key(customer["id"]))
    elif str(customer.get("email") or "").strip():
        held = await _holding(sa.and_(_imported_with_email(customer["email"]), _store() == shop_key(shop)))
    if orders:
        async with SessionLocal() as session:
            for cid in (await session.scalars(sa.select(Projection.company_id).distinct().where(
                    key.in_([order_key(o) for o in orders])))).all():
                held.setdefault(str(cid), [])
    return dict(sorted(held.items()))


# The Shopify customers erased on this installation, by id alone, held in the installation's
# runtime state: outside every company, so neither a company backup restored here nor a System
# Recovery from before the erasure brings a customer back (reapply_erasures).
ERASED_CUSTOMERS = "erased_shopify_customers"


async def erased_customers(session, *, create: bool = False) -> list[str]:
    """The registered erased customers' Shopify ids, locked until the caller's transaction
    ends. ``create`` locks them even before the first erasure is recorded (customer_erased)."""
    from celerp.services.runtime_state import lock_runtime_state
    row = await lock_runtime_state(session, create=create)
    return list(((row.value if row is not None else None) or {}).get(ERASED_CUSTOMERS, []))


async def customer_erased(session, customer_id) -> bool:
    """Whether the customer was erased on this installation, asked in the transaction that
    writes their contact, before its other locks: an erasure arriving now records the customer
    after that transaction ends, then finds the contact it wrote."""
    return str(customer_id) in await erased_customers(session, create=True)


async def record_erased(session, customer_ids) -> None:
    """Register the customers as erased before their records are erased, so an erasure
    that stops part way is finished by the next reapply_erasures. The caller commits."""
    from celerp.services.runtime_state import lock_runtime_state
    ids = {str(c) for c in customer_ids}
    if not ids:
        return
    row = await lock_runtime_state(session)
    value = dict(row.value or {})
    known = set(value.get(ERASED_CUSTOMERS, []))
    if not ids <= known:
        row.value = {**value, ERASED_CUSTOMERS: sorted(known | ids)}


async def _register(customer_ids) -> None:
    from celerp.db import SessionLocal
    async with SessionLocal() as session:
        await record_erased(session, customer_ids)
        await session.commit()


async def _erase(company_id: str, customers: list[str]) -> bool:
    """Erase what the company holds for the customers; False while Contacts is off for it, when
    the company is told once, naming no one, what to turn on."""
    try:
        for held in customers:
            await upsert.redact_shopify_customer(company_id, held)
    except ModuleRefused:
        await _tell(company_id, "notice.shopify_privacy_waits", {})
        return False
    return True


async def reapply_erasures() -> None:
    """Erase again every registered customer a company still holds a contact for: a company
    restored from a backup older than the erasure, a recovered installation, and a company
    Contacts was off for. Run after a company restore, after a System Recovery and at every
    start; erasing an erased contact changes nothing. One company's failure stops no other."""
    import logging
    from celerp.db import SessionLocal, among
    async with SessionLocal() as session:
        ids = await erased_customers(session)
    if not ids:
        return
    for company_id, customers in (await _holding(among(_import_key(), [customer_key(i) for i in ids]))).items():
        try:
            await _erase(company_id, customers)
        except Exception:  # noqa: BLE001 - the next pass retries
            logging.getLogger(__name__).warning("A Shopify customer erasure could not be finished for company %s",
                                                company_id, exc_info=True)


EXPORT_PAGE = f"{SETTINGS_PAGE}/privacy-export"
EXPORT_COLUMNS = ("record", "field", "value")


def _fields(state: dict, prefix: str = ""):
    """Every field a record holds, nested ones named by their path, lists as JSON."""
    for name, value in sorted(state.items()):
        if isinstance(value, dict):
            yield from _fields(value, f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}", json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value


async def _customers_with_email(company_id: str, email: str) -> list[str]:
    """The Shopify ids of the customers with this email the company imported from its own
    store: the one recorded for its connection, kept after a disconnect. A company with none
    recorded has the store its matching contacts name, when they all name the same one."""
    from celerp.db import SessionLocal
    from celerp.importers.schema import CIFEntityType
    from celerp.models.connector_source import ConnectorSource
    from celerp.models.projections import Projection
    cid = uuid.UUID(str(company_id))
    named = sa.and_(Projection.company_id == cid, _imported_with_email(email))
    async with SessionLocal() as session:
        source = await session.get(ConnectorSource, (str(cid), SHOPIFY))
        stores = [shop_key(source.store_handle)] if source is not None else list((await session.scalars(
            sa.select(_store()).distinct().where(Projection.entity_type == CIFEntityType.CONTACT.value, named))).all())
    if len(stores) != 1 or not stores[0]:
        return []
    return (await _holding(sa.and_(named, _store() == stores[0]))).get(str(cid), [])


async def customer_export(company_id: str, customers: list[str], orders: list[str]) -> list[dict]:
    """What the company holds for the Shopify customers a data request names, each by Shopify
    id or by email (_customers_with_email), one row per field of each record: every contact
    they were imported as (upsert.shopify_customer_contacts, so only while Contacts runs) and
    every imported order the request names."""
    from celerp.db import SessionLocal
    from celerp.models.projections import Projection
    from ui.components.operation_key import FIELD
    held: dict[str, dict] = {}
    for customer in customers:
        for customer_id in await _customers_with_email(company_id, customer) if "@" in customer else [customer]:
            held.update(await upsert.shopify_customer_contacts(company_id, customer_id))
    async with SessionLocal() as session:
        held.update((await session.execute(sa.select(Projection.entity_id, Projection.state).where(
            Projection.company_id == uuid.UUID(str(company_id)),
            Projection.state[FIELD].as_string().in_([order_key(o) for o in orders]))
            .order_by(Projection.entity_id))).all())
    return [dict(zip(EXPORT_COLUMNS, (eid, *field))) for eid, state in held.items() for field in _fields(state)]


def _export_link(customers: list[str], orders: list) -> str:
    return f"{EXPORT_PAGE}?{urlencode([('customer', c) for c in customers] + [('order', o) for o in orders])}"


async def _shopify_companies() -> list[str]:
    """The companies with a Shopify connection on this install."""
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        return list((await session.scalars(sa.select(ConnectorConfig.company_id).where(
            ConnectorConfig.connector == SHOPIFY))).all())


def _personal():
    """The imported contact still holds something its customer gave: a field that is not as
    the erasure leaves it. An erased contact keeps its import key, so the key alone does
    not say."""
    from celerp.models.projections import Projection
    left = []
    for field, blank in anonymized_customer("").items():
        value = Projection.state[field].as_string()
        left.append(value.is_not(None) if blank is None
                    else value != sa.literal(blank) + sa.func.substr(_import_key(), len(customer_key("")) + 1))
    return sa.or_(*left, *(Projection.state[("attributes", place)].as_string().is_not(None)
                           for place in CUSTOMER_PLACE))


async def holds_store_data() -> bool:
    """Whether a company here has a Shopify connection, or holds an imported contact not yet
    erased: what a privacy request may still have to reach. One SELECT. An imported order
    does not count: it holds no customer details and stays in the books after an erasure."""
    from celerp.db import SessionLocal
    from celerp.importers.schema import CIFEntityType
    from celerp.models.connector_config import ConnectorConfig
    from celerp.models.projections import Projection
    async with SessionLocal() as session:
        return bool(await session.scalar(sa.select(sa.or_(
            sa.exists().where(ConnectorConfig.connector == SHOPIFY),
            sa.exists().where(Projection.entity_type == CIFEntityType.CONTACT.value, _imported(), _personal())))))


async def _tell(company_id: str, key: str, params: dict, action_url: str = SETTINGS_PAGE) -> None:
    from celerp.db import SessionLocal
    from celerp.notifications import service as notification_service
    async with SessionLocal() as session:
        await notification_service.notify_once_keyed(
            session, uuid.UUID(company_id), notification_service.INTEGRATIONS, key, params,
            action_url=action_url)
        await session.commit()


async def _connection(company_id: str):
    from celerp.db import SessionLocal
    from celerp.models.connector_config import ConnectorConfig
    async with SessionLocal() as session:
        return await session.scalar(sa.select(ConnectorConfig.id).where(
            ConnectorConfig.company_id == company_id, ConnectorConfig.connector == SHOPIFY))


async def _remove_ended_link(company_id: str) -> bool | None:
    """Remove the company's Shopify connection when the relay links this install to no
    store now: True when removed, False when a link stays (another store, or the erased one
    installed again), None while the relay cannot say (unreachable, or no usable relay
    session: not_connected). The relay is asked with no
    transaction open; the connection is then removed under the exclusive ownership lock
    only when it is still the one that was checked."""
    from celerp.connectors.execution import ExecutionRefused, store_context
    from celerp.connectors.ownership import (
        ConnectorOwnershipError, lock_connector_operation, release_connector_ownership)
    from celerp.db import SessionLocal
    checked = await _connection(company_id)
    if checked is None:
        return False
    try:
        if await store_context(company_id, SHOPIFY) is not None:
            return False
    except ExecutionRefused as exc:
        if exc.reason in ("relay_unavailable", "not_connected"):
            return None
        return False  # the relay holds a link it refuses to sync now: it is not the erased one
    async with SessionLocal() as session:
        try:
            row = await lock_connector_operation(session, company_id, SHOPIFY, exclusive=True)
        except ConnectorOwnershipError:
            return False
        if row is None or row.id != checked:
            return False
        await release_connector_ownership(session, company_id, SHOPIFY)
        await session.commit()
    return True


async def _store_customers(shop: str) -> dict[str, list[str]]:
    """By company, the customers imported from the store (_holding). A contact with no store
    recorded came from the store recorded for its company's connection; with none recorded
    either, from the store the request names, which the relay sends only to an install it
    recorded as linked to that store."""
    from celerp.db import SessionLocal
    from celerp.models.connector_source import ConnectorSource
    from celerp.models.projections import Projection
    async with SessionLocal() as session:
        sources = (await session.execute(sa.select(ConnectorSource.company_id, ConnectorSource.store_handle).where(
            ConnectorSource.connector == SHOPIFY))).all()
    elsewhere = [uuid.UUID(cid) for cid, handle in sources if shop_key(handle) != shop_key(shop)]
    return await _holding(sa.and_(
        _imported(),
        sa.or_(_store() == shop_key(shop),
               sa.and_(_store().is_(None), Projection.company_id.not_in(elsewhere)))))


async def _erase_store_customers(shop: str) -> tuple[set[str], bool]:
    """Erase what the ended store's customers gave from every company holding it: the companies
    erased from, and whether it is done. Nothing is erased while the store is the one linked
    now (it was installed again), whether or not it may sync yet, and it is not done while the
    relay cannot say which one is. The customers are not registered as erased (record_erased):
    the erasure ends with the uninstall, and a store that comes back imports its customers
    again."""
    from celerp.connectors import relay_token
    holding = await _store_customers(shop)
    if not holding:
        return set(), True
    try:
        linked = await relay_token.linked_shopify_store()
    except (relay_token.RelayUnavailable, relay_token.StoreSyncRefused, relay_token.ConnectorUpgradeRequired):
        return set(), False
    if linked is not None and shop_key(linked) == shop_key(shop):
        return set(), True
    erased = {company_id for company_id, customers in holding.items() if await _erase(company_id, customers)}
    return erased, len(erased) == len(holding)


async def receive_compliance(payload: dict) -> bool:
    """Handle one Shopify privacy request; True once handled for every company it applies
    to, False while the relay cannot say which store is linked, or Contacts is off for a company
    whose contacts are to be erased."""
    topic, data = payload.get("topic"), payload.get("data") or {}
    shop = str(data.get("shop_domain") or "")
    customer = data.get("customer") or {}
    if topic in CUSTOMER_TOPICS:
        done = True
        request = (data.get("data_request") or {}).get("id") or "--"
        orders = (data.get("orders_requested") or []) if topic == "customers/data_request" else []
        erasure = topic == "customers/redact"
        if erasure and customer.get("id") is not None:
            # Before the lookup and whoever holds them: an import still running holds them only later.
            await _register([customer["id"]])
        holding = await _holding_companies(customer, shop, orders)
        if erasure:
            await _register({held for customers in holding.values() for held in customers})
        for company_id, customers in holding.items():
            try:
                if not erasure:
                    for held in customers:
                        await upsert.shopify_customer_contacts(company_id, held)
                    await _tell(company_id, "notice.shopify_data_request", {"shop": shop, "request": request},
                                _export_link(customers, orders))
                else:
                    # While Contacts is off the request stays unacknowledged, so it comes again.
                    done = await _erase(company_id, customers) and done
            except ModuleRefused:
                await _tell(company_id, "notice.shopify_privacy_waits", {})
                done = False
        return done
    if topic == "shop/redact":
        ended = {company_id: await _remove_ended_link(company_id) for company_id in await _shopify_companies()}
        decided = None not in ended.values()
        told = {company_id for company_id, removed in ended.items() if removed}
        if decided:
            erased, decided = await _erase_store_customers(shop)
            told |= erased
        for company_id in sorted(told):
            await _tell(company_id, "notice.shopify_erased", {"shop": shop})
        return decided
    return False
