# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A shop order draws an item's stock exactly once, unless the count the item started from
already left its goods out, however the item came to be linked to the store's product. Celerp's
own count is what lay on the shelf: goods shipped by then are out of it. The store's figure
leaves out every order the store had taken when it was read."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

import celerp.connectors.upsert as u
from celerp.models.projections import Projection
from connector_test_support import item_state, seed_company
from test_shopify_order_stock_draw import (  # noqa: F401
    DOC, _held, _import as _import_shopify, _order as _shopify_order, _restocked, _sellable, db)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running")]

HOUR = 3600
# Hours from now. The item's count starts at START; a later link is made now.
START = -10
ORDERS = {  # taken, shipped
    "open_before": (-12, None),
    "open_after": (-5, None),
    "shipped_in_the_gap": (-5, -4),
    "shipped_before": (-14, -12),
}
OWN = {"open_before": 8, "open_after": 8, "shipped_in_the_gap": 8, "shipped_before": 10}
STORE = {"open_before": 10, "open_after": 8, "shipped_in_the_gap": 8, "shipped_before": 10}
FIRST = {"open_before": 8, "open_after": 8, "shipped_in_the_gap": 10, "shipped_before": 10}
# How the item came to its link, whose count it started from, and what is left of its 10.
TABLE = [
    ("first_link", "own", FIRST), ("first_link_by_hand", "own", FIRST), ("first_link_takes_values", "own", FIRST),
    ("created", "store", STORE),
    ("reconnected", "own", OWN), ("reconnected", "store", STORE),
    ("reconnected_twice", "own", OWN), ("reconnected_twice", "store", STORE),
    ("reconnected_by_hand", "own", OWN), ("reconnected_by_hand", "store", STORE),
    ("reconnected_unrecorded", "store", STORE),
    ("back_from_another_store", "own", OWN), ("back_from_another_store", "store", STORE),
    ("moved", "own", OWN), ("moved", "store", OWN), ("moved_by_hand", "store", OWN),
    ("another_store", "own", FIRST), ("another_store", "store", FIRST),
    ("read_again", "own", OWN), ("read_again", "store", STORE),
    ("moved_and_back", "own", OWN), ("moved_and_back", "store", STORE),
]

# What happens to the item's quantity at STATED, with its link kept or cut and made again.
STATED = -3
LATER_ORDERS = {**ORDERS, "shipped_after": (-5, -1)}
# A person finds 8 on the shelf: goods shipped by then are out of the 8, all others are still in it.
COUNTED = {"open_before": 6, "open_after": 6, "shipped_in_the_gap": 8, "shipped_before": 8, "shipped_after": 6}
# Anything else moves the quantity and says nothing of the shelf: the orders draw as before it.
NOT_COUNTED = {"own": {**OWN, "shipped_after": 8}, "store": {**STORE, "shipped_after": 8}}
ADJUSTED = "item.quantity.adjusted"
AUDIT = {"reason": "audit", "source_list_id": "list:a", "prior_qty": 10.0}
# Each writer's events (type, data, source, metadata), whether they state the shelf, and the quantity moved.
CHANGES = {
    "count_by_hand": ([(ADJUSTED, {"new_qty": 8.0, "reason": "recount"}, "api", {})], True, 0),
    "count_in_the_quantity_field": (
        [("item.updated", {"fields_changed": {"quantity": {"old": 10.0, "new": 8.0}}}, "api", {})], True, 0),
    "audit": ([(ADJUSTED, {"new_qty": 8.0, **AUDIT}, "audit", {"audit_id": "list:a"})], True, 0),
    "audit_undone": ([(ADJUSTED, {"new_qty": 8.0, **AUDIT}, "audit", {"audit_id": "list:a"}),
                      (ADJUSTED, {"new_qty": 10.0, "reason": "audit_undo", "source_list_id": "list:a"}, "audit",
                       {"audit_id": "list:a"})], False, 0),
    "count_then_another_audit_undone": (
        [(ADJUSTED, {"new_qty": 8.0}, "api", {}),
         (ADJUSTED, {"new_qty": 5.0, **AUDIT, "prior_qty": 8.0}, "audit", {"audit_id": "list:a"}),
         (ADJUSTED, {"new_qty": 8.0, "reason": "audit_undo", "source_list_id": "list:a"}, "audit",
          {"audit_id": "list:a"})], True, 0),
    "split": ([(ADJUSTED, {"new_qty": 7.0}, "api", {"reason": "split_parent"})], False, -3),
    "production_use": ([("item.consumed", {"quantity_consumed": 3.0}, "api", {"manufacturing_order_id": "mfg:1"})], False, -3),
    "back_from_production": ([(ADJUSTED, {"new_qty": 13.0, "reason": "production_return", "quantity_returned": 3.0}, "api",
                               {"manufacturing_order_id": "mfg:1"})], False, 3),
    "supplier_return": ([(ADJUSTED, {"new_qty": 7.0, "reason": "damaged"}, "api", {"reason": "supplier_return"})], False, -3),
    "receipt": ([(ADJUSTED, {"new_qty": 13.0}, "api", {"source_doc": "doc:po"})], False, 3),
}


def _hours(hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


@pytest.fixture
def clock(monkeypatch):
    """The time a link is made at, as the inventory service reads it."""
    from celerp_inventory import services

    class Clock(datetime):
        hours = 0.0

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=cls.hours)

    monkeypatch.setattr(services, "datetime", Clock)
    return Clock


class Shop:
    def __init__(self, session, cid, platform, clock):
        self.session, self.cid, self.platform, self.clock = session, cid, platform, clock
        self.item = None

    def _identity(self, product: str) -> tuple[str, str | None]:
        return (product, f"{product}1") if self.platform == "shopify" else (product, None)

    async def link(self, product="701", *, read=0.0, quantity=10, **fields):
        from celerp_inventory.services import upsert_external_product

        product_id, variant = self._identity(product)
        outcome, item = await upsert_external_product(
            str(self.cid), platform=self.platform, product_id=product_id, variation_id=variant, sku="TEE-S",
            name="Tee", quantity=quantity, seed_quantity=True, read_at=_hours(read),
            link_fields={"manage_stock": True} if self.platform == "woocommerce" else {}, **fields)
        self.item = self.item or item
        assert item == self.item, outcome

    async def link_by_hand(self, product="701"):
        from celerp.connectors.product_links import variant_key
        from celerp_inventory.services import set_external_link

        product_id, variant = self._identity(product)
        await set_external_link(self.session, self.cid, self.item, self.platform, {
            "product_id": product_id, "sync_enabled": True, **({variant_key(self.platform): variant} if variant else {})})
        await self.session.commit()

    async def disconnect(self):
        from celerp.connectors.product_links import detach_product_links

        await detach_product_links(self.session, self.cid, self.platform)
        await self.session.commit()

    async def deleted_there(self):
        from celerp_inventory.services import set_external_link_state

        await set_external_link_state(self.session, self.cid, self.item, self.platform, remote_deleted=True)
        await self.session.commit()

    async def change(self, events: list[tuple], hours: float) -> None:
        """The quantity events of one of the app's writers, ``hours`` from now."""
        from celerp.events.engine import emit_event
        from celerp.models.ledger import LedgerEntry

        for n, (event_type, data, source, metadata) in enumerate(events):
            entry = await emit_event(
                self.session, company_id=self.cid, entity_id=self.item, entity_type="item", event_type=event_type,
                data=data, actor_id=None, location_id=None, source=source, idempotency_key=f"change:{n}", metadata_=metadata)
            await self.session.execute(sa.update(LedgerEntry).where(LedgerEntry.id == entry.id).values(
                ts=datetime.fromisoformat(_hours(hours + n / 100))))
        await self.session.commit()

    async def recorded(self) -> dict:
        self.session.expire_all()
        return (await item_state(self.session, self.cid, self.item))["external_links"][self.platform]

    async def order(self, taken: float, shipped: float | None, product: str) -> None:
        product_id, variant = self._identity(product)
        if self.platform == "shopify":
            order = _shopify_order(2, created_at=_hours(taken), updated_at=_hours(shipped or taken))
            order["line_items"][0].update(product_id=product_id, variant_id=variant)
            if shipped is not None:
                order |= {"fulfillment_status": "fulfilled", "fulfillments": [
                    {"id": 1, "created_at": _hours(shipped),
                     "line_items": [{"id": order["line_items"][0]["id"], "quantity": 2}]}]}
            for _ in range(2):
                assert await _import_shopify(self.cid, order) == []
            return

        def stated(hours: float) -> str:
            return datetime.fromisoformat(_hours(hours)).replace(tzinfo=None).isoformat("T", "seconds")

        order = {"id": 900, "number": "900", "status": "processing" if shipped is None else "completed",
                 "currency": "USD", "total": "10.00", "total_tax": "0", "payment_method": "stripe",
                 "date_created_gmt": stated(taken), "date_paid_gmt": stated(taken),
                 "date_completed_gmt": None if shipped is None else stated(shipped), "shipping_lines": [],
                 "fee_lines": [], "line_items": [{"product_id": int(product_id), "variation_id": 0, "sku": "TEE-S",
                                                  "name": "Tee", "quantity": 2, "total": "10.00", "total_tax": "0"}]}
        for _ in range(2):
            await u.upsert_order_from_woocommerce(str(self.cid), order)


async def _item_of_celerps_own(shop) -> None:
    from celerp.events.engine import emit_event

    shop.item = "item:tee"
    await emit_event(shop.session, company_id=shop.cid, entity_id=shop.item, entity_type="item",
                     event_type="item.created", data={"sku": "TEE-S", "name": "Tee", "sell_by": "piece", "quantity": 10.0},
                     actor_id=None, location_id=None, source="test", idempotency_key="tee", metadata_={})
    await shop.session.commit()


async def _come_to(shop, way: str, count: str) -> str:
    """Take the item through ``way``; the store product its orders name now."""
    first = way.startswith("first_link")
    if count == "own":
        await _item_of_celerps_own(shop)
    shop.clock.hours = 0 if first else START
    if way == "first_link_by_hand":
        await shop.link_by_hand()
    else:
        await shop.link(read=0 if first else START, link_only=way != "first_link_takes_values", quantity=10 if count == "store" else 4)
    shop.clock.hours = 0
    if way.startswith("reconnected") or way in ("back_from_another_store", "another_store"):
        if way == "reconnected_unrecorded":
            await _forget_the_moment(shop)
        await shop.disconnect()
    if way in ("back_from_another_store", "another_store"):
        await shop.link("801")
    if way == "back_from_another_store":
        await shop.disconnect()
    if way == "reconnected_twice":
        await shop.link()
        await shop.disconnect()
    if way.startswith("moved"):
        await shop.deleted_there()
    if way == "moved_and_back":
        await shop.deleted_there()
        await shop.link("801")
        await shop.deleted_there()
    product = "801" if way in ("moved", "moved_by_hand", "another_store") else "701"
    if way.endswith("by_hand"):
        await shop.link_by_hand(product)
    elif way not in ("created", "another_store") and not first:
        await shop.link(product, quantity=4)
    return product


async def _forget_the_moment(shop) -> None:
    """The item as a release that recorded no moment left it: its ledger alone dates the link."""
    from celerp.models.ledger import LedgerEntry

    row = await shop.session.get(Projection, {"company_id": shop.cid, "entity_id": shop.item}, with_for_update=True)
    entry = (await shop.session.scalars(sa.select(LedgerEntry).where(
        LedgerEntry.company_id == shop.cid, LedgerEntry.entity_id == shop.item,
        LedgerEntry.event_type == "item.created"))).one()
    links = {shop.platform: {k: v for k, v in entry.data["external_links"][shop.platform].items() if k != "stock_read_at"}}
    row.state = {**row.state, "external_links": links}
    await shop.session.flush()
    await shop.session.execute(sa.update(LedgerEntry).where(LedgerEntry.id == entry.id).values(
        data={**entry.data, "external_links": links}, ts=datetime.fromisoformat(_hours(START))))
    await shop.session.commit()


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
@pytest.mark.parametrize("way,count,left", TABLE, ids=[f"{way}-{count}" for way, count, _ in TABLE])
async def test_an_order_draws_the_item_once_unless_its_count_left_the_goods_out(db, clock, platform, way, count, left):  # noqa: F811
    wrong = {}
    for name, (taken, shipped) in ORDERS.items():
        shop = Shop(db, await seed_company(db, f"Count {name}"), platform, clock)
        product = await _come_to(shop, way, count)
        await shop.order(taken, shipped, product)
        if (got := await _sellable(db, shop.cid, shop.item)) != left[name]:
            wrong[name] = (got, left[name])
    assert not wrong


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
@pytest.mark.parametrize("count", ["own", "store"])
@pytest.mark.parametrize("reconnected", [True, False], ids=["reconnected", "connected_throughout"])
@pytest.mark.parametrize("change", CHANGES)
async def test_a_count_made_after_the_link_is_the_one_the_item_goes_on_from(
        db, clock, platform, count, reconnected, change):  # noqa: F811
    events, states_the_shelf, moved = CHANGES[change]
    wrong = {}
    for name, (taken, shipped) in LATER_ORDERS.items():
        shop = Shop(db, await seed_company(db, f"Count {name}"), platform, clock)
        if count == "own":
            await _item_of_celerps_own(shop)
        clock.hours = START
        await shop.link(read=START)
        if reconnected:
            await shop.disconnect()
        await shop.change(events, STATED)
        clock.hours = 0
        if reconnected:
            await shop.link(quantity=4)
        await shop.order(taken, shipped, "701")
        right = COUNTED[name] if states_the_shelf else NOT_COUNTED[count][name] + moved
        if (got := await _sellable(db, shop.cid, shop.item)) != right:
            wrong[name] = (got, right)
    assert not wrong


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
async def test_an_unchanged_second_sync_leaves_the_link_as_it_is(db, clock, platform):  # noqa: F811
    shop = Shop(db, await seed_company(db, "Count"), platform, clock)
    await shop.link(read=START)
    before = await shop.recorded()
    await shop.link()
    assert await shop.recorded() == before


# An order of five, sent in parts. Shipments as (hours from now, how many).
SENT = {
    "nothing": [], "part_before": [(-4, 2)], "part_after": [(-1, 2)],
    "count_between_parts": [(-4, 2), (-1, 3)], "all_before": [(-5, 2), (-4, 3)], "all_after": [(-2, 2), (-1, 3)],
}
OF_FIVE = 5


def _sent(taken: float, sent: list[tuple], **fields) -> dict:
    order = _shopify_order(OF_FIVE, created_at=_hours(taken), updated_at=_hours(max([taken, *(when for when, _ in sent)])))
    line = order["line_items"][0]["id"]
    out = sum(count for _, count in sent)
    return order | {
        "fulfillment_status": "fulfilled" if out == OF_FIVE else "partially_fulfilled" if out else "unfulfilled",
        "fulfillments": [{"id": n, "created_at": _hours(when), "line_items": [{"id": line, "quantity": count}]}
                         for n, (when, count) in enumerate(sent)]} | fields


async def _counted_shop(db, clock, name: str, found: float | None) -> Shop:  # noqa: F811
    """A shop whose item the store gave 10 at START, and of which a person found ``found`` at STATED."""
    shop = Shop(db, await seed_company(db, f"Sent {name}"), "shopify", clock)
    clock.hours = START
    await shop.link(read=START)
    clock.hours = 0
    if found is not None:
        await shop.change([(ADJUSTED, {"new_qty": float(found)}, "api", {})], STATED)
    return shop


async def _invoice(shop) -> dict:
    shop.session.expire_all()
    return (await shop.session.get(Projection, {"company_id": shop.cid, "entity_id": DOC})).state


@pytest.mark.parametrize("taken", [-12, -6, -2.5], ids=["before_the_store_was_read", "before_the_count", "after_the_count"])
@pytest.mark.parametrize("by_a_person", [True, False], ids=["counted", "store_figure"])
async def test_an_order_sent_in_parts_holds_what_was_still_in_the_count(db, clock, by_a_person, taken):  # noqa: F811
    wrong = {}
    for name, sent in SENT.items():
        if any(when < taken for when, _ in sent):
            continue
        gone = sum(count for when, count in sent if when <= STATED)
        found = 10 - gone if by_a_person else None
        left = gone if by_a_person else OF_FIVE if taken < START else 0
        shop = await _counted_shop(db, clock, name, found)
        for _ in range(2):
            assert await _import_shopify(shop.cid, _sent(taken, sent)) == []
            got = (await _held(db, shop.cid), await _sellable(db, shop.cid, shop.item))
            right = (OF_FIVE - left, (found or 10) - (OF_FIVE - left))
            if got != right:
                wrong[name] = (got, right)
        invoice = await _invoice(shop)
        assert (invoice["line_items"][0]["quantity"], invoice["total"]) == (OF_FIVE, 50)
    assert not wrong


async def test_the_rest_of_an_order_sent_in_parts_leaves_the_line_as_it_was_bound(db, clock):  # noqa: F811
    shop = await _counted_shop(db, clock, "later", 8)
    for sent in ([(-4, 2)], [(-4, 2), (-1, 3)], [(-1, 3)]):  # sent on, then the first part's delivery cancelled
        assert await _import_shopify(shop.cid, _sent(-6, sent)) == []
        assert (await _held(db, shop.cid), await _sellable(db, shop.cid, shop.item)) == (3, 5)


@pytest.mark.parametrize("kind,quantity,held,flagged", [
    ("return", 5, 0, False), ("cancel", 5, 0, False), ("cancel", 3, 3, True), ("no_restock", 5, 3, False)])
async def test_a_restock_gives_back_what_the_line_held(db, clock, kind, quantity, held, flagged):  # noqa: F811
    shop = await _counted_shop(db, clock, "restocked", 8)
    await _import_shopify(shop.cid, _sent(-6, [(-4, 2)]))
    for _ in range(2):
        short = await _import_shopify(shop.cid, _sent(-6, [(-4, 2)], refunds=[_restocked(kind, quantity)]))
        assert bool(short) == flagged
        assert (await _held(db, shop.cid), await _sellable(db, shop.cid, shop.item)) == (held, 8 - held)


async def test_the_invoice_ships_and_takes_back_what_the_line_held(db, clock):  # noqa: F811
    from celerp_docs.doc_service import _owner_actor
    from celerp_docs.routes import _fulfill_lines_impl, _get_doc, _reserve_lines_impl

    shop = await _counted_shop(db, clock, "shipped", 8)
    order = _sent(-6, [(-4, 2)], financial_status="pending")
    assert await _import_shopify(shop.cid, order) == []
    row = await _get_doc(db, shop.cid, DOC, for_update=True)
    row.state = {**row.state, "status": "awaiting_payment"}
    await db.commit()
    actor = await _owner_actor(db, shop.cid, "Shopify")

    async def out() -> float:
        db.expire_all()
        rows = await db.scalars(sa.select(Projection).where(
            Projection.company_id == shop.cid, Projection.entity_type == "item"))
        return sum(r.state["quantity"] for r in rows if r.state.get("status") == "sold")

    # Released by hand, the line ships the same three from free stock.
    await _reserve_lines_impl(await _get_doc(db, shop.cid, DOC, for_update=True), DOC, "available", [0], actor, db,
                              may_acquire=False)
    assert await _sellable(db, shop.cid, shop.item) == 8
    await _fulfill_lines_impl(DOC, [0], str(shop.cid), actor, db)
    assert (await out(), await _sellable(db, shop.cid, shop.item)) == (3, 5)
    assert await _import_shopify(shop.cid, order) == [], "what was shipped is what the line held"
    assert await _import_shopify(shop.cid, order | {"refunds": [_restocked("return", 5)]}) != [], "still out here"
    await _reserve_lines_impl(await _get_doc(db, shop.cid, DOC, for_update=True), DOC, "reserved", [0], actor, db,
                              may_acquire=True)
    assert (await out(), await _held(db, shop.cid), await _sellable(db, shop.cid, shop.item)) == (0, 3, 5)


@pytest.mark.parametrize("undo", ["void", "draft"])
async def test_an_order_voided_and_restored_or_put_back_to_draft_holds_what_its_line_held(db, clock, undo):  # noqa: F811
    """A void order holds nothing until it is restored; a draft keeps its hold, as any draft does."""
    from celerp_docs import routes
    from celerp_docs.doc_service import _owner_actor

    shop = await _counted_shop(db, clock, undo, 8)
    order = _sent(-6, [(-4, 2)], financial_status="pending")
    assert await _import_shopify(shop.cid, order) == []
    row = await routes._get_doc(db, shop.cid, DOC, for_update=True)
    row.state = {**row.state, "status": "awaiting_payment"}
    await db.commit()
    by = {"company_id": str(shop.cid), "user": await _owner_actor(db, shop.cid, "Shopify"), "session": db}

    async def now() -> tuple[str, float, float]:
        return ((await _invoice(shop))["status"], await _held(db, shop.cid),
                await _sellable(db, shop.cid, shop.item))

    assert await now() == ("awaiting_payment", 3, 5)
    if undo == "draft":
        await routes.revert_doc_to_draft(DOC, routes.DocRevertBody(), _=None, **by)
        assert await now() == ("draft", 3, 5)
    else:
        await routes.void_document(DOC, routes.DocVoidBody(), **by)
        assert await now() == ("void", 0, 8)
        await _import_shopify(shop.cid, order)
        assert await now() == ("void", 0, 8)
        await routes.unvoid_doc(DOC, routes.DocUnvoidBody(), _=None, **by)
    await _import_shopify(shop.cid, order)
    assert (await now())[1:] == (3, 5)


async def test_a_line_that_grew_draws_only_what_the_count_still_held(db, clock):  # noqa: F811
    """A line of two that had all left is not drawn; edited to five, its other three are."""
    shop = await _counted_shop(db, clock, "grown", 8)
    order = _sent(-6, [(-4, 2)])
    two = {**order, "line_items": [{**order["line_items"][0], "quantity": 2}], "total_price": "20.00"}
    assert await _import_shopify(shop.cid, two) == []
    assert await _sellable(db, shop.cid, shop.item) == 8
    assert await _import_shopify(shop.cid, order) == []
    assert (await _held(db, shop.cid), await _sellable(db, shop.cid, shop.item)) == (3, 5)


async def test_the_cost_of_a_part_drawn_line_is_that_of_the_goods_it_draws(db, clock):  # noqa: F811
    from celerp.services.auto_je import compute_doc_cogs

    shop = await _counted_shop(db, clock, "cost", 8)
    await _import_shopify(shop.cid, _sent(-6, [(-4, 2)]))
    cogs = await compute_doc_cogs(db, shop.cid, await _invoice(shop), span_lots=True, doc_id=DOC)
    (line,) = cogs.allocations.values()
    assert sum(lot["qty"] for lot in line["lots"]) == 3 and not line["provisional_qty"]
