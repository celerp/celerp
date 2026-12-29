# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A shop order draws an item's stock exactly once, unless the count the item started from
already left its goods out, however the item came to be linked to the store's product. Celerp's
own count is what lay on the shelf: goods shipped by then are out of it. The store's figure
leaves out every order the store had taken when it was read."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import celerp.connectors.upsert as u
from connector_test_support import item_state, seed_company
from test_shopify_order_stock_draw import _import as _import_shopify, _order as _shopify_order, _sellable, db  # noqa: F401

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
        import sqlalchemy as sa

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
    import sqlalchemy as sa

    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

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
