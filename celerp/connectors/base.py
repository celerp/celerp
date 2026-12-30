# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""
Connector base interface.

Each connector (Shopify, QuickBooks, Xero, ...) implements ConnectorBase.
Connectors do NOT hold OAuth tokens directly - tokens are brokered by the
CelERP relay service and injected at call time via ConnectorContext.

Sync direction is set per kind of record (see EntityFlow):
  - INBOUND: external platform -> Celerp (pull products, orders, contacts)
  - OUTBOUND: Celerp -> external platform (push items, invoices, inventory)
  - BOTH: bidirectional
  - OFF: not synced
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from celerp.connectors.upsert import UnreadRecord


class SyncDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"
    BOTH = "both"
    OFF = "off"


class SyncEntity(str, Enum):
    PRODUCTS = "products"
    SUBSCRIPTIONS = "subscriptions"
    ORDERS = "orders"
    CONTACTS = "contacts"
    INVENTORY = "inventory"
    INVOICES = "invoices"
    DOCUMENTS = "documents"
    ATTACHMENTS = "attachments"
    JOURNALS = "journals"
    PERIOD_LOCK = "period_lock"


class ConnectorCategory(str, Enum):
    WEBSITE = "website"
    ACCOUNTING = "accounting"


class SyncFrequency(str, Enum):
    REALTIME = "realtime"   # webhook-driven (e-commerce only)
    MANUAL = "manual"       # user clicks Sync Now
    DAILY = "daily"         # once per day at configured hour


# The one list of sync entities. Inbound entities are pulled from the platform; the
# *_out entities are pushed from Celerp to the platform, in dispatch order (documents
# before the stock counts and files that refer to them). Each entity is run by the
# connector method named sync_<entity>.
INBOUND_ENTITIES = ("products", "subscriptions", "orders", "contacts", "inventory", "journals", "period_lock")
OUTBOUND_ENTITIES = (
    "products_out", "contacts_out", "journals_out", "invoices_out", "documents_out",
    "inventory_out", "attachments_out",
)


@dataclass(frozen=True)
class EntityFlow:
    """One kind of record a person sets a direction for, and the syncs that carry it
    each way: ``inbound`` names INBOUND_ENTITIES pulled from the platform,
    ``outbound`` names OUTBOUND_ENTITIES pushed to it."""
    inbound: tuple[str, ...] = ()
    outbound: tuple[str, ...] = ()

    def allowed(self) -> tuple[SyncDirection, ...]:
        """The directions this record can be set to: the ways the connector can carry
        it, both when it carries it each way, and always Off."""
        values = []
        if self.inbound:
            values.append(SyncDirection.INBOUND)
        if self.outbound:
            values.append(SyncDirection.OUTBOUND)
        if self.inbound and self.outbound:
            values.append(SyncDirection.BOTH)
        return (*values, SyncDirection.OFF)

    def widest(self) -> SyncDirection:
        """The direction carrying the record every way the connector can."""
        return self.allowed()[-2] if len(self.allowed()) > 1 else SyncDirection.OFF

    def runs(self, direction: SyncDirection) -> tuple[str, ...]:
        """The syncs this record runs when set to ``direction``."""
        pulls = direction in (SyncDirection.INBOUND, SyncDirection.BOTH)
        pushes = direction in (SyncDirection.OUTBOUND, SyncDirection.BOTH)
        return (*(self.inbound if pulls else ()), *(self.outbound if pushes else ()))


class DirectionError(ValueError):
    """A record was set to a direction its connector cannot sync it in."""


def _direction_of(directions: dict | None, key: str) -> SyncDirection:
    try:
        return SyncDirection((directions or {}).get(key, SyncDirection.OFF.value))
    except ValueError:
        return SyncDirection.OFF


def entity_allowed(connector: "ConnectorBase", entity: str, directions: dict | None) -> bool:
    """Whether the sync ``entity`` runs under these per-record directions."""
    return any(
        entity in flow.runs(_direction_of(directions, key))
        for key, flow in connector.entity_flows.items()
    )


def direction_label(connector: "ConnectorBase", direction: SyncDirection, lang: str | None = None) -> str:
    """How a direction reads to a person, naming the platform."""
    from ui.i18n import t

    return t(f"connectors.flow_dir_{direction.value}", lang, service=connector.display_name)


def entity_flow_label(key: str, lang: str | None = None) -> str:
    """The name a person knows one kind of record by."""
    from ui.i18n import t

    return t(f"connectors.flow_{key}", lang)


def flow_of(connector: "ConnectorBase", entity: str) -> str | None:
    """The kind of record whose direction runs the sync ``entity``."""
    return next((key for key, flow in connector.entity_flows.items()
                 if entity in (*flow.inbound, *flow.outbound)), None)


def flow_direction(connector: "ConnectorBase", entity: str, directions: dict | None) -> SyncDirection:
    """The direction set on the kind of record that carries the sync ``entity``, Off when
    the connector carries no such sync. The one reader for "is this record on at all":
    callers name a sync, never a connector's own record key."""
    key = flow_of(connector, entity)
    return _direction_of(directions, key) if key is not None else SyncDirection.OFF


def dependency_message(connector: "ConnectorBase", entity: str, needed: str, lang: str | None = None) -> str:
    """Why the sync ``entity`` cannot run while the sync it needs, ``needed``, is Off."""
    from ui.i18n import t

    return t("connectors.err_flow_needs", lang, entity=entity_flow_label(flow_of(connector, entity), lang),
             needed=entity_flow_label(flow_of(connector, needed), lang), service=connector.display_name)


def waits_message(connector: "ConnectorBase", entity: str, needed: list[str], lang: str | None = None) -> str:
    """Why the sync ``entity`` waits: the syncs it needs have not completed since the
    connection was made."""
    from ui.i18n import t

    return t("connectors.err_flow_waits", lang, entity=entity_flow_label(flow_of(connector, entity), lang),
             needed=", ".join(entity_flow_label(flow_of(connector, dep), lang) for dep in needed),
             service=connector.display_name)


def validate_directions(connector: "ConnectorBase", directions: dict) -> dict[str, str]:
    """Return a full per-record direction map for ``connector``, every record named.
    Raises DirectionError naming the record and the direction it cannot take, or a
    record sent while a record it needs is Off."""
    from ui.i18n import t

    unknown = set(directions) - set(connector.entity_flows)
    if unknown:
        raise DirectionError(t("connectors.err_unknown_flow", entity=", ".join(sorted(unknown)),
                               service=connector.display_name))
    out: dict[str, str] = {}
    for key, flow in connector.entity_flows.items():
        raw = directions.get(key, SyncDirection.OFF.value)
        try:
            value = SyncDirection(raw)
        except ValueError:
            value = None
        if value not in flow.allowed():
            raise DirectionError(t(
                "connectors.err_flow_direction", entity=entity_flow_label(key),
                direction=direction_label(connector, value) if value else str(raw),
                service=connector.display_name,
            ))
        out[key] = value.value
    runs = {entity for key, flow in connector.entity_flows.items() for entity in flow.runs(SyncDirection(out[key]))}
    for entity, needs in sorted(connector.outbound_dependencies.items()):
        if entity in runs and (off := sorted(needs - runs)):
            raise DirectionError(dependency_message(connector, entity, off[0]))
    return out


def restored_directions(connector: "ConnectorBase") -> dict[str, str]:
    """A company restored from a backup pushes nothing outward until its owner says so:
    each record that can come in does, the rest are Off."""
    return {
        key: (SyncDirection.INBOUND if flow.inbound else SyncDirection.OFF).value
        for key, flow in connector.entity_flows.items()
    }


@dataclass
class ConnectorContext:
    """Runtime context injected per sync call. Never stored on the connector."""
    company_id: str
    access_token: str          # short-lived token from relay service; empty for connectors whose calls go through the relay
    store_handle: str | None = None   # e.g. Shopify myshopify domain
    extra: dict[str, Any] | None = None
    not_before: datetime | None = None  # the relay's import_not_before: nothing is imported from before it


@dataclass
class RemoteProduct:
    """One sellable product as a platform holds it (a variation counts as its own),
    read the same way for a sync and for the first sync's preview."""
    key: str                    # the platform identity: product id, or "product:variation"
    product_id: str
    variation_id: str | None
    sku: str                    # "" when the platform has none
    name: str
    description: str | None
    price: float | None
    modified: datetime | None   # when the platform last changed it
    stock: float | None = None  # the platform's stock count; None when it does not count it
    # Where the platform holds that count, when it holds it in more than one place
    # (Shopify: the inventory item at its one location); empty otherwise.
    stock_at: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)  # platform fields only its sync reads


@dataclass
class RemoteOrder:
    """One order (or invoice) as a platform holds it, for the first sync's preview.
    ``posts`` is whether importing it issues an invoice that posts revenue and stock."""
    id: str
    number: str
    status: str
    created: datetime | None
    total: float | None
    currency: str | None
    posts: bool


@dataclass
class ExternalImportRecord:
    """What a connector's product import did, for its attention list and its undo.

    ``created``: (entity id, ledger key of its creation) for each item it created.
    ``linked``: {"entity_id", "remote", "restore", "applied"} for each existing item it
    newly linked by SKU, and in a first sync for each it found by its link: ``remote`` the store product's identity it linked to, ``restore``
    the item's values before the store's replaced them and ``applied`` the store's values
    written (both None when the item kept its own). A first sync adds ``files``, the ids
    of the files it pulled onto the item, and its undo an ``outcome``. ``conflicts``: {"entity_id", "fields"} for each linked item
    whose field changed in both systems, each field with both values.

    ``first_sync``: (company id, connector) when the import is that connection's first
    sync. Each creation and link is then recorded on the first sync's import batch and
    undo record in the transaction that makes it (``hold`` at its start, ``attribute``
    before its commit), so a stop between two writes loses neither."""
    created: list[tuple[str, str]] = field(default_factory=list)
    linked: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    first_sync: tuple[str, str] | None = None

    async def hold(self, session) -> None:
        """At the start of a write this record will attribute: the company, then the first
        sync's record (lock order: company, first sync, the write's own rows, import batch)."""
        if self.first_sync is not None:
            from celerp.connectors.sync_runner import _locked_first_sync

            await _locked_first_sync(session, *self.first_sync)

    async def created_here(self, session, entity_id: str | None) -> bool:
        """Whether this first sync created the item, read in the transaction ``hold`` began:
        its import batch lists it. The batch is only added to under the first sync's record,
        which the caller holds, so it is read without a lock of its own."""
        if self.first_sync is None or entity_id is None:
            return False
        from celerp.connectors.sync_runner import _locked_first_sync
        from celerp.models.import_batch import ImportBatch

        row = await _locked_first_sync(session, *self.first_sync)
        batch = None if row is None or row.batch_id is None else await session.get(ImportBatch, uuid.UUID(row.batch_id))
        return batch is not None and entity_id in batch.entity_ids

    async def attribute(self, session, *, created: tuple[str, str] | None = None,
                        linked: dict | None = None) -> None:
        """Record one creation or link in the caller's transaction, which ``hold`` began.
        Recording one already there changes nothing; a link made again after its undo
        settled is a new entry, so its own undo restores it."""
        if created is not None:
            self.created.append(created)
        if linked is not None:
            self.linked.append(linked)
        if self.first_sync is None:
            return
        from celerp.connectors.sync_runner import _first_sync_batch, _locked_first_sync

        row = await _locked_first_sync(session, *self.first_sync)
        if row is None:  # the connection is gone, and its first sync with it
            return
        if linked is not None:
            undo = dict(row.undo or {})
            links = list(undo.get("links") or [])
            at = next((i for i, link in enumerate(links)
                       if _open_link(link, linked["entity_id"], linked.get("remote"))), None)
            if at is None:
                undo["links"] = [*links, linked]
                row.undo = undo
            elif linked.get("applied"):
                # Taken again (a retry, or a value the store changed since): the values the
                # item had before the first take stay the ones to bring back.
                links[at] = {**links[at], "restore": {**linked["restore"], **(links[at].get("restore") or {})},
                             "applied": {**(links[at].get("applied") or {}), **linked["applied"]}}
                undo["links"] = links
                row.undo = undo
        batch = await _first_sync_batch(session, row) if created is not None else None
        if batch is not None and created[0] not in batch.entity_ids:
            batch.entity_ids = [*batch.entity_ids, created[0]]
            batch.idempotency_keys = [*batch.idempotency_keys, created[1]]
            batch.row_count = len(batch.entity_ids)

    async def attribute_files(self, entity_id: str) -> None:
        """In a short transaction of its own, after the files were pulled: the files this
        first sync pulled onto an item it created join its import batch, and those it pulled
        onto an item it linked join that link's undo record. A file is this first sync's when
        its attachment names the first sync (first_sync_metadata), never by its key, so a file
        an earlier connection pulled stays out and a pull a stop interrupted is recorded on the retry."""
        if self.first_sync is None:
            return

        import sqlalchemy as sa

        from celerp.connectors.sync_runner import _first_sync_batch, _locked_first_sync
        from celerp.db import get_session_ctx
        from celerp.models.ledger import LedgerEntry

        async with get_session_ctx() as session:
            row = await _locked_first_sync(session, *self.first_sync)
            if row is None or row.operation_id is None:  # no first sync names a file
                return
            batch = await _first_sync_batch(session, row)
            links = list((row.undo or {}).get("links") or [])
            at = next((i for i, link in enumerate(links) if _open_link(link, entity_id)), None)
            if (batch is None or entity_id not in batch.entity_ids) and at is None:
                return
            pulled = (await session.execute(sa.select(LedgerEntry.idempotency_key, LedgerEntry.data).where(
                LedgerEntry.company_id == uuid.UUID(str(row.company_id)), LedgerEntry.entity_id == entity_id,
                LedgerEntry.event_type == "item.file.attached",
                LedgerEntry.metadata_[FIRST_SYNC_METADATA_KEY].as_string() == row.operation_id,
            ).order_by(LedgerEntry.id))).all()
            if at is None:
                new = [key for key, _data in pulled if key not in batch.idempotency_keys]
                if new:
                    batch.idempotency_keys = [*batch.idempotency_keys, *new]
            else:
                files = list(links[at].get("files") or [])
                new = [data["file_id"] for _key, data in pulled if data["file_id"] not in files]
                if new:
                    links[at] = {**links[at], "files": [*files, *new]}
                    row.undo = {**row.undo, "links": links}
            if new:
                await session.commit()


def _open_link(link: dict, entity_id: str, remote: dict | None = None) -> bool:
    """Whether an undo record's link is the one for this item (and store product, when
    given) that its undo has not settled yet."""
    return (link["entity_id"] == entity_id and "outcome" not in link
            and (remote is None or link.get("remote") == remote))


@dataclass
class FirstSync:
    """A first sync's choices for its product pass, and what that pass did.

    ``match``: "keep" links products that match by SKU keeping Celerp's values,
    "take" replaces them with the platform's. ``create``: whether products new to
    Celerp are created (only when products come in). ``batch_id``: the import batch
    the items it creates join, so its undo removes them with their opening stock.
    ``record``: the ExternalImportRecord the pass fills in, bound to the first sync.
    ``operation``: the first sync's own id, put on the creation of each document it
    imports (``first_sync_metadata``) so its summary lists them.
    ``completed``: the resources an earlier attempt completed, which this one skips.
    ``reviewed``: the store products its preview showed, remote key -> the item each links
    to (None: created); the first sync acts on these only."""
    match: str
    create: bool
    batch_id: str | None
    record: ExternalImportRecord
    operation: str
    reviewed: dict[str, str | None]
    completed: frozenset[str] = frozenset()


FIRST_SYNC_METADATA_KEY = "first_sync"
# A sync step's outcome when it wrote a new record (SyncResult.count).
CREATED = "created"
# The connected account's handle in a connector's account answer.
ACCOUNT = "account"


def first_sync_metadata(operation: str | None) -> dict:
    """The metadata of a record's creating event naming the first sync that imported it."""
    return {FIRST_SYNC_METADATA_KEY: operation} if operation else {}


class IssueRefused(Exception):
    """The check before issuing refused a shop order under a tax authority obligation: the
    order is kept as a draft, and ``detail`` is the refusal Issue on the document answers."""

    def __init__(self, detail):
        super().__init__(str(detail))
        self.detail = detail


class GovernedChange(Exception):
    """A platform changed an order whose invoice is issued under a tax authority obligation and
    the change was not recorded, or sent an invoice under the number of another one here
    (``doc_id``): ``detail`` says what a person does next. ``signature`` names
    the order state only a person reconciles (a refund, a changed order); ``payment`` is what
    the platform reports paid when its payment waits (the authority's answer, a deposit
    account) and a later run records."""

    def __init__(self, detail, *, doc_id: str, signature: str | None = None, payment: dict | None = None):
        super().__init__(str(detail))
        self.detail, self.doc_id, self.signature, self.payment = detail, doc_id, signature, payment


@dataclass
class SyncResult:
    entity: SyncEntity
    direction: SyncDirection = SyncDirection.INBOUND
    created: int = 0
    updated: int = 0
    skipped: int = 0
    # Each error a line of text; a refusal is kept as its keyed refusal's JSON (execution.stored_line).
    errors: list[str] | None = None
    # Records the run could not import and that a person must resolve, one
    # dict per record: {"id", "label", "reason"}. They do not fail the run;
    # the next run retries them and keeps the ones that still fail. A sync
    # that tracks attention always returns a list (empty when nothing waits);
    # None means the run produced no list and the previous one stands.
    attention: list[dict] | None = None
    # The run did not go ahead because modules were being changed (ModuleBusy): the same
    # run can succeed when tried again.
    busy: bool = False
    # The run was refused for a reason only the company can clear (a module turned off, the
    # direction, a changed store, a lapsed connection, no such sync): kept on the history as
    # an actionable failure, never retried on its own.
    final: bool = False
    # The refusal that stopped the run (a module off or busy, a lapsed connection, an update
    # needed): a person waiting on the run is answered with it; ``errors`` keeps its line.
    refusal: Exception | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def record(self, outcome: str) -> None:
        """Tally a `connector_upsert`/push outcome ("created" | "updated" | "noop")."""
        if outcome == "created":
            self.created += 1
        elif outcome == "updated":
            self.updated += 1
        else:
            self.skipped += 1


def storable(value):
    """``value`` of a platform's answer with the characters no database text can hold taken
    care of: a NUL is left out, half of a character pair becomes "?"."""
    if isinstance(value, str):
        return value.replace("\0", "").encode("utf-8", "replace").decode()
    if isinstance(value, list):
        return [storable(entry) for entry in value]
    if isinstance(value, dict):
        return {storable(key): storable(entry) for key, entry in value.items()}
    return value


def listed(answer, key: str, service: str) -> list:
    """The list under ``key`` of a platform's answer, its text ``storable``. An answer that
    does not hold it is a failed read, never an empty list: a run that took it for one would
    move past what it did not read."""
    from celerp.accounting_roles import Refused

    rows = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        raise Refused("connectors.list_unreadable", service=service)
    return storable(rows)


async def follow_pages(ask: Callable[[dict[str, Any]], Awaitable[tuple[list, dict[str, Any] | None]]],
                       query: dict[str, Any]) -> list:
    """Every item of a paged remote list: ``ask(query)`` answers one page's items and the
    query for the next page, or None after the last."""
    items: list = []
    while query is not None:
        page, query = await ask(query)
        items.extend(page)
    return items


def store_holds_records(matches: list[bool]) -> bool:
    """A store holds imported records when most of the sampled records match
    it, one entry per sampled record, a record the store did not return
    counting as a mismatch. One edited record does not disprove it."""
    return bool(matches) and sum(matches) * 2 > len(matches)


def contact_matches(stored: dict, remote: dict) -> bool:
    """A store's customer is the imported contact when it has the same email,
    or the same phone when there is no email, or the same name when there is
    neither."""
    for key in ("email", "phone", "name"):
        if stored.get(key):
            return str(stored[key]).strip().casefold() == str(remote.get(key) or "").strip().casefold()
    return False


class ConnectorBase(ABC):
    """Abstract base for all platform connectors (inbound + outbound)."""

    name: str
    display_name: str
    # The kinds of record a person sets a direction for, in the order they are shown.
    entity_flows: dict[str, EntityFlow]
    category: ConnectorCategory
    conflict_strategy: dict[str, str]
    # Connected by a link code (the store's app and Celerp each show one), never by an
    # OAuth authorization from here.
    connects_by_link: bool = False
    # Syncs that send records referring to records another sync sends (a journal names
    # its contacts): each runs only once the syncs it needs have completed.
    outbound_dependencies: dict[str, frozenset[str]] = {}
    # Syncs that wait, in a run that has them, for another that failed. Unlike a dependency,
    # the other may be Off.
    outbound_after: dict[str, frozenset[str]] = {}
    # The platform's words for an order's status, each with the label a person reads it
    # by (connectors.order_status_<label>); a status not named reads as the platform's word.
    order_statuses: dict[str, str] = {}

    @property
    def default_directions(self) -> dict[str, str]:
        """Directions a new connection starts with: every record each way the connector
        can carry it. A connector whose first sync should start narrower overrides this."""
        return {key: flow.widest().value for key, flow in self.entity_flows.items()}

    # A person reviews and starts this connector's first sync; until it completes,
    # nothing runs on a schedule, from a webhook or from the outbound queue.
    reviewed_first_sync: bool = False

    # The document state key naming the platform record an imported invoice came from.
    imported_doc_marker: str | None = None

    # Order and customer numbers are only unique within one store, so imported
    # records are tied to the store they came from (see bind_connector_store).
    store_scoped_ids: bool = True

    async def same_store(self, ctx: ConnectorContext, records: list[dict]) -> bool:
        """True when the store in ctx still holds most of these imported
        document states. Connectors that cannot tell return False."""
        return False

    async def preview_products(self, ctx: ConnectorContext) -> list[RemoteProduct | UnreadRecord]:
        """Every product the platform holds, read only, and an UnreadRecord for each one the
        import leaves out. Override if products sync."""
        return []

    async def preview_orders(self, ctx: ConnectorContext, orders_from: datetime) -> list[RemoteOrder | UnreadRecord]:
        """The platform's orders placed on or after ``orders_from``, read only, and an
        UnreadRecord for each one that cannot be read. Override if orders sync."""
        return []

    async def before_outbound(self, ctx: ConnectorContext, now: datetime | None = None) -> None:
        """Called once before a run sends anything, e.g. to warn about expiring credentials."""
        return None

    @abstractmethod
    async def sync_products(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull products/variants from platform -> Celerp items."""
        ...

    @abstractmethod
    async def sync_orders(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull orders from platform -> Celerp documents."""
        ...

    async def sync_inventory(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull inventory levels from platform -> Celerp. Override if supported."""
        raise NotImplementedError(f"{self.name} does not support inventory sync")

    async def sync_contacts(self, ctx: ConnectorContext, since: datetime | None = None) -> SyncResult:
        """Pull customers/vendors from platform -> Celerp CRM. Override if supported."""
        raise NotImplementedError(f"{self.name} does not support contact sync")

    async def sync_contacts_out(self, ctx: ConnectorContext) -> SyncResult:
        """Send company contacts to an approved external recipient."""
        raise NotImplementedError(f"{self.name} does not support outbound contact sync")

    async def sync_products_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp items -> platform. Override if supported."""
        raise NotImplementedError(f"{self.name} does not support outbound product sync")

    async def sync_invoices_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp invoices -> platform. Override if supported."""
        raise NotImplementedError(f"{self.name} does not support outbound invoice sync")

    async def sync_inventory_out(self, ctx: ConnectorContext) -> SyncResult:
        """Push Celerp inventory -> platform. Override if supported."""
        raise NotImplementedError(f"{self.name} does not support outbound inventory sync")

    # -- Webhook lifecycle (override for e-commerce connectors) ----------------

    async def list_webhooks(self, ctx: ConnectorContext, webhook_url: str) -> list[dict]:
        """Celerp's hooks on the platform delivering to `webhook_url`. Override if supported."""
        return []

    async def create_webhook(self, ctx: ConnectorContext, webhook_url: str, topic: str,
                             secret: str | None) -> dict:
        raise NotImplementedError(f"{self.name} has no webhooks")

    async def update_webhook(self, ctx: ConnectorContext, webhook_id, secret: str) -> dict:
        raise NotImplementedError(f"{self.name} has no webhooks")

    async def get_webhook(self, ctx: ConnectorContext, webhook_id) -> dict | None:
        raise NotImplementedError(f"{self.name} has no webhooks")

    async def delete_webhook(self, ctx: ConnectorContext, webhook_id) -> None:
        raise NotImplementedError(f"{self.name} has no webhooks")

    async def deregister_webhooks(
        self, ctx: ConnectorContext, webhook_url: str, webhook_ids: list[str]
    ) -> None:
        """Remove the known webhooks and any others delivering to `webhook_url`.
        Override if supported."""
        pass

    def webhook_topics(self, directions: dict) -> list[str]:
        """The webhook topics these per-record directions listen to. Override if supported."""
        return []

    def validate_webhook(self, payload: bytes, signature: str, secret: str) -> bool:
        """Validate HMAC-SHA256 webhook signature. Works for Shopify and WooCommerce."""
        computed = hmac.new(secret.encode(), payload, hashlib.sha256).digest()
        expected = base64.b64encode(computed).decode()
        return hmac.compare_digest(expected, signature)
