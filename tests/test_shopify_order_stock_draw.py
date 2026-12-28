# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A Shopify order takes its goods out of Celerp's sellable stock, as the store took them off
its shelf when the order was placed: once, however often the order is imported again, and
back when Shopify restocks them on a refund or a cancel. A line Celerp has no free stock for
is imported all the same and waits on the sync's attention list. The figure both sides last
agreed (the link's stock_agreed) moves with the draw, so the next stock push sees the sale
as explained and holds nothing."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

import celerp.connectors.upsert as u
from connector_test_support import seed_company
from test_helpers import own_sessions_on

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running")]

DOC = "doc:shopify:order:6001"
LINE = "gid://shopify/LineItem/61"
BINDING = {"inventory_item": "gid://shopify/InventoryItem/7011", "location": "gid://shopify/Location/1"}


@pytest_asyncio.fixture
async def db(session, monkeypatch):
    monkeypatch.setattr("celerp.db.SessionLocal", await own_sessions_on(session))
    return session


async def _linked_variant(session, *, on_hand: float, agreed: float | None = None,
                          read_at: datetime | None = None) -> tuple:
    """A company whose Celerp product is linked to Shopify variant 7011, with ``on_hand`` free
    units in one lot, and the figure both sides last agreed when ``agreed`` is given. The
    store's figure was read at ``read_at`` when given."""
    from celerp.models.projections import Projection
    from celerp_inventory.services import set_external_link_state, upsert_external_product

    cid = await seed_company(session, "ShopDraw")
    _, root = await upsert_external_product(
        str(cid), platform="shopify", product_id="701", variation_id="7011", sku="TEE-S",
        name="Tee", link_fields={"sync_enabled": True}, read_at=read_at.isoformat() if read_at else None)
    now = datetime.now(timezone.utc)
    session.add(Projection(
        company_id=cid, entity_id="item:tee-lot", entity_type="item", version=1,
        created_at=now, updated_at=now,
        state={"sku": "TEE-S", "name": "Tee", "quantity": on_hand, "status": "available",
               "sell_by": "piece", "lot": True, "parent_item_id": root, "allow_splitting": True}))
    await session.commit()
    if agreed is not None:
        await set_external_link_state(session, cid, root, "shopify", link_updates={
            "stock_agreed": {**BINDING, "available": agreed}}, source="connector")
        await session.commit()
    return cid, root


def _order(quantity: int = 2, **fields) -> dict:
    """An order of the linked variant, placed after its link was made unless stated."""
    return {"created_at": _at(datetime.now(timezone.utc), 3600), "id": 6001, "name": "#2001", "financial_status": "paid", "currency": "USD",
            "total_price": f"{10 * quantity}.00",
            "line_items": [{"id": LINE, "title": "Tee", "quantity": quantity, "price": "10.00",
                            "product_id": "701", "variant_id": "7011", "sku": "TEE-S"}],
            **fields}


def _restocked(kind: str, quantity: int = 2) -> dict:
    return {"id": 9101, "refund_line_items": [
        {"line_item_id": LINE, "quantity": quantity, "restock_type": kind}]}


async def _held(session, cid) -> float:
    from celerp.models.projections import Projection

    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"))).scalars().all()
    return sum(float(r.state.get("quantity") or 0) for r in rows
               if r.state.get("status") == "reserved" and r.state.get("status_doc_id") == DOC)


async def _sellable(session, cid, root) -> float:
    from celerp.models.projections import Projection
    from celerp_inventory.services import aggregate_sellable_quantity_for_anchor

    session.expire_all()
    anchor = await session.get(Projection, {"company_id": cid, "entity_id": root})
    return await aggregate_sellable_quantity_for_anchor(session, cid, anchor)


async def _import(cid, order, first_sync=None) -> list:
    """One order as the sync imports it: the invoice, then its stock."""
    await u.upsert_order_from_shopify(str(cid), order, first_sync)
    return await u.draw_shopify_order_stock(str(cid), str(order["id"]))


async def test_a_paid_order_draws_its_lines_once(db):
    cid, root = await _linked_variant(db, on_hand=5)
    assert await _import(cid, _order()) == []
    assert await _held(db, cid) == 2
    assert await _sellable(db, cid, root) == 3


async def test_a_draw_that_carves_a_lot_keeps_what_the_store_says_is_owed(db):
    """Two of a lot of five are carved off for the line, which rebinds it; the paid invoice
    still owes nothing, as the store stated, and is not counted from payments Celerp holds."""
    from celerp.models.projections import Projection

    cid, _root = await _linked_variant(db, on_hand=5)
    await u.upsert_order_from_shopify(str(cid), _order())
    db.expire_all()
    stated = (await db.get(Projection, {"company_id": cid, "entity_id": DOC})).state
    assert stated["amount_outstanding"] == 0 and stated["status"] == "closed"
    assert await u.draw_shopify_order_stock(str(cid), "6001") == []
    db.expire_all()
    doc = (await db.get(Projection, {"company_id": cid, "entity_id": DOC})).state
    assert doc["line_items"][0]["item_id"] != "item:tee-lot", "the line holds the carved units"
    assert doc["amount_outstanding"] == 0


async def test_importing_the_same_order_again_draws_nothing_more(db):
    from celerp.models.ledger import LedgerEntry

    async def stock_events() -> int:
        db.expire_all()
        return len((await db.execute(select(LedgerEntry.id).where(
            LedgerEntry.company_id == cid, LedgerEntry.entity_type == "item"))).all())

    cid, root = await _linked_variant(db, on_hand=5)
    await _import(cid, _order())
    events = await stock_events()
    for _ in range(2):
        assert await _import(cid, _order()) == []
    assert await stock_events() == events
    # The order as it stands now is the record: a third import of it changes nothing at all.
    assert await u.upsert_order_from_shopify(str(cid), _order()) == "noop"
    assert await _held(db, cid) == 2
    assert await _sellable(db, cid, root) == 3


@pytest.mark.parametrize("kind,fields,sellable", [
    ("return", {"financial_status": "refunded"}, 5),
    ("cancel", {"financial_status": "refunded", "cancelled_at": "2026-12-20T10:00:00Z"}, 5),
    ("no_restock", {"financial_status": "refunded"}, 3),
])
async def test_a_refund_or_cancel_that_restocks_gives_the_goods_back(db, kind, fields, sellable):
    """Shopify puts goods back on its shelf only when the refund or cancel says it restocks
    them; Celerp gives back what Shopify restocked, and keeps the draw when it did not."""
    cid, root = await _linked_variant(db, on_hand=5)
    await _import(cid, _order())
    assert await _import(cid, _order(refunds=[_restocked(kind)], **fields)) == []
    assert await _sellable(db, cid, root) == sellable
    assert await _held(db, cid) == 5 - sellable


async def test_a_line_with_no_free_stock_is_imported_and_waits_on_the_attention_list(db):
    from celerp.models.projections import Projection

    cid, root = await _linked_variant(db, on_hand=1)
    short = await _import(cid, _order())
    assert short and "TEE-S" in " ".join(short)
    db.expire_all()
    doc = await db.get(Projection, {"company_id": cid, "entity_id": DOC})
    assert doc is not None and doc.state["total"] == 20.0  # the sale itself is imported
    assert await _held(db, cid) == 0 and await _sellable(db, cid, root) == 1
    # Stock counted in later is set aside by the next import, and the line leaves the list.
    lot = await db.get(Projection, {"company_id": cid, "entity_id": "item:tee-lot"})
    lot.state = {**lot.state, "quantity": 4}
    await db.commit()
    assert await u.draw_shopify_order_stock(str(cid), "6001") == []
    assert await _held(db, cid) == 2


async def test_the_agreed_figure_moves_with_the_draw_so_the_next_push_holds_nothing(db):
    """Agreed 5 on both sides; the store sells 2 (store 3) and Celerp receives 2 more of its
    own (7) before the order is imported. Drawn, Celerp has 5 and the agreed figure is the
    store's 3: the push sets the store to 5 instead of holding the variant."""
    from celerp.connectors.shopify import ShopifyConnector, _STOCK_SET
    from celerp.models.projections import Projection
    from celerp.connectors.product_links import external_link_for_state

    cid, root = await _linked_variant(db, on_hand=7, agreed=5)
    assert await _import(cid, _order()) == []
    db.expire_all()
    link = external_link_for_state((await db.get(
        Projection, {"company_id": cid, "entity_id": root})).state, "shopify")
    assert link["stock_agreed"] == {**BINDING, "available": 3}

    connector = ShopifyConnector()
    sets: list = []

    async def settle(ctx, client, item, link, intent):
        sets.append(intent)
        return True

    async def record(ctx, item, link, updates):
        link.update(updates)

    connector._settle_stock, connector._record_stock = settle, record
    item = {"external_link": dict(link), "quantity": await _sellable(db, cid, root)}
    target = (BINDING["inventory_item"], BINDING["location"], 3)
    assert await connector._stock_step(SimpleNamespace(), None, item, target, None) == _STOCK_SET
    assert [(s["from"], s["to"]) for s in sets] == [(3, 5)]


async def test_an_order_placed_before_the_link_read_the_store_draws_nothing(db):
    """The store's figures a link was made with already count every order placed before they
    were read, so such an order, from the first sync or a later one, never draws stock again."""
    from celerp_inventory.services import set_external_link_state

    cid, root = await _linked_variant(db, on_hand=5)
    await set_external_link_state(db, cid, root, "shopify", link_updates={
        "stock_read_at": datetime.now(timezone.utc).isoformat()}, source="connector")
    await db.commit()
    assert await _import(cid, _order(created_at="2020-01-01T00:00:00Z"),
                         SimpleNamespace(operation="first-sync-1")) == []
    assert await _held(db, cid) == 0
    # A later refund of such an order gives back nothing it never took.
    assert await _import(cid, _order(created_at="2020-01-01T00:00:00Z", refunds=[_restocked("return")],
                                     financial_status="refunded")) == []
    assert await _sellable(db, cid, root) == 5


async def test_an_order_placed_between_the_read_and_the_link_draws_its_goods(db):
    """A large catalogue takes a while to write: an order placed after the store's figure was
    read and before the product's link was written is not in that figure, so it draws."""
    read = datetime.now(timezone.utc) - timedelta(hours=1)
    cid, root = await _linked_variant(db, on_hand=5, read_at=read)
    assert await _import(cid, _order(created_at=_at(read, 1800))) == []
    assert await _held(db, cid) == 2
    assert await _sellable(db, cid, root) == 3


async def _pulled_variant(session, available: int, first_sync=None) -> tuple:
    """A company whose product sync read Shopify variant 7011 with ``available`` units, so the
    product was created holding the store's figure as it was read, and the time of the read."""
    from unittest.mock import AsyncMock, patch

    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.models.projections import Projection
    from connector_test_support import shopify_from_rest, shopify_graphql_url

    cid = await seed_company(session, "ShopPull")
    ctx = ConnectorContext(company_id=str(cid), access_token="shpat_x", store_handle="pull-store.myshopify.com")
    before = datetime.now(timezone.utc)
    with respx.mock(assert_all_called=False) as mock, \
            patch("celerp.connectors.shopify.pull_store_files", new_callable=AsyncMock):
        mock.post(shopify_graphql_url("pull-store")).mock(side_effect=shopify_from_rest(httpx.Response(
            200, json={"products": [{"id": 701, "title": "Tee", "variants": [
                {"id": 7011, "sku": "TEE-S", "title": "Default Title", "price": "10.00",
                 "inventory_quantity": available, "inventory_management": "shopify"}]}]})))
        result = await ShopifyConnector().sync_products(ctx, first_sync=first_sync)
    assert result.created == 1, result
    session.expire_all()
    [root] = (await session.execute(select(Projection.entity_id).where(
        Projection.company_id == cid, Projection.entity_type == "item"))).scalars().all()
    return cid, root, before


def _at(when: datetime, seconds: int) -> str:
    return (when + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


async def test_incremental_new_product_with_open_order_counts_sale_once(db):
    """Shopify's available figure already leaves out the units its open orders hold, so a
    product a later sync creates from that figure is not drawn again by an order placed before
    the read; an order placed after it draws."""
    cid, root, read = await _pulled_variant(db, 8)
    assert await _sellable(db, cid, root) == 8
    assert await _import(cid, _order(financial_status="pending", created_at=_at(read, -3600))) == []
    assert await _held(db, cid) == 0
    assert await _sellable(db, cid, root) == 8
    later = {**_order(created_at=_at(read, 3600)), "id": 6002, "name": "#2002"}
    later["line_items"] = [{**later["line_items"][0], "id": "gid://shopify/LineItem/62"}]
    assert await _import(cid, later) == []
    assert await _sellable(db, cid, root) == 6


@pytest.mark.parametrize("identity", ["link", "legacy_key"])
async def test_an_order_inside_the_stock_an_earlier_release_imported_is_not_drawn_again(db, identity):
    """A release before orders drew stock imported a product holding the store's figure and
    recorded no read time on its link, or kept the store's product in the item's key alone.
    The ledger says when the link was made: an order placed before that is in the figure
    already and draws nothing, one placed after it draws. Later changes to the item do not
    move that moment."""
    from celerp.connectors.product_links import external_link_for_state
    from celerp.events.engine import emit_event
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    cid, root = await seed_company(db, "ShopUpgrade"), "item:shopify:701:7011"
    imported = datetime(2026, 3, 1, tzinfo=timezone.utc)
    data = {"sku": "TEE-S", "name": "Tee", "sell_by": "piece", "quantity": 8.0,
            "idempotency_key": "shopify:701:7011"}
    if identity == "link":
        data["external_links"] = {"shopify": {
            "product_id": "701", "variant_id": "7011", "sync_enabled": True, "remote_deleted": False}}
    created = await emit_event(
        db, company_id=cid, entity_id=root, entity_type="item", event_type="item.created", data=data,
        actor_id=None, location_id=None, source="connector", idempotency_key="old-import", metadata_={})
    created.ts = imported
    link = external_link_for_state((await db.get(
        Projection, {"company_id": cid, "entity_id": root})).state, "shopify")
    await emit_event(
        db, company_id=cid, entity_id=root, entity_type="item", event_type="item.updated",
        data={"fields_changed": {"external_links": {
            "old": data.get("external_links"), "new": {"shopify": {**link, "field_note": "later"}}}}},
        actor_id=None, location_id=None, source="connector", idempotency_key="old-touch", metadata_={})
    await db.commit()
    assert await db.scalar(select(LedgerEntry.ts).where(LedgerEntry.id == created.id)) == imported

    assert await _import(cid, _order(created_at=_at(imported, -3600))) == []
    assert await _held(db, cid) == 0
    assert await _sellable(db, cid, root) == 8
    later = {**_order(created_at=_at(imported, 3600)), "id": 6002, "name": "#2002"}
    later["line_items"] = [{**later["line_items"][0], "id": "gid://shopify/LineItem/62"}]
    assert await _import(cid, later) == []
    assert await _sellable(db, cid, root) == 6


async def test_first_sync_order_after_product_read_draws_stock(db):
    """An order placed after the first sync read the store's figure is not in that figure:
    it draws its goods like any later order."""
    first = SimpleNamespace(operation="first-sync-1", reviewed={}, choices={})
    cid, root, read = await _pulled_variant(db, 10, first_sync=None)
    assert await _import(cid, _order(created_at=_at(read, 3600)), first) == []
    assert (await _doc_state(db, cid)).get("shopify_stock_draw") is True
    assert await _held(db, cid) == 2
    assert await _sellable(db, cid, root) == 8


@pytest.mark.parametrize("later_page", ["products", "variants"])
async def test_order_during_product_read_draws_once(db, later_page):
    """An order placed after the read began but before the page holding its variant was read is
    already left out of the figure that page gave: importing it leaves Celerp at the store's
    figure."""
    import asyncio
    import json
    from unittest.mock import AsyncMock, patch

    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.product_links import external_link_for_state
    from celerp.connectors.shopify import ShopifyConnector
    from celerp.models.projections import Projection
    from connector_test_support import _GQL_NODES, _page, shopify_graphql_url

    def product(pid: int, variant: int, sku: str) -> dict:
        return _GQL_NODES["products"]({"id": pid, "title": sku, "variants": [
            {"id": variant, "sku": sku, "title": "Default Title", "price": "10.00",
             "inventory_quantity": 6, "inventory_management": "shopify"}]})

    placed: list[datetime] = []
    more = {"hasNextPage": True, "endCursor": "next"}
    first, tee = product(700, 7001, "CUP"), product(701, 7011, "TEE-S")
    if later_page == "variants":
        tee_variants = tee["variants"]
        tee["variants"] = {"nodes": first["variants"]["nodes"], "pageInfo": more}

    async def store(request):
        variables = json.loads(request.content)["variables"]
        if not variables.get("after"):
            node = first if later_page == "products" else tee
            return httpx.Response(200, json={"data": {"products": {
                "nodes": [node], "pageInfo": more if later_page == "products" else {"hasNextPage": False}}}})
        await asyncio.sleep(0.01)
        placed.append(datetime.now(timezone.utc))  # the shopper buys 2 of the 8: this page reads 6
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"data": {"products": _page([tee])} if later_page == "products"
                                         else {"node": {"variants": tee_variants}}})

    cid = await seed_company(db, "ShopReadRace")
    ctx = ConnectorContext(company_id=str(cid), access_token="shpat_x", store_handle="pull-store.myshopify.com")
    with respx.mock(assert_all_called=False) as mock, \
            patch("celerp.connectors.shopify.pull_store_files", new_callable=AsyncMock):
        mock.post(shopify_graphql_url("pull-store")).mock(side_effect=store)
        result = await ShopifyConnector().sync_products(ctx)
    assert result.created == 2 and len(placed) == 1, result
    db.expire_all()
    [root] = [p.entity_id for p in (await db.execute(select(Projection).where(
        Projection.company_id == cid, Projection.entity_type == "item"))).scalars()
        if str(external_link_for_state(p.state, "shopify").get("variant_id")) == "7011"]

    assert await _import(cid, _order(created_at=_at(placed[0], 0))) == []
    assert await _sellable(db, cid, root) == 6


async def _doc_state(session, cid) -> dict:
    from celerp.models.projections import Projection

    session.expire_all()
    doc = await session.get(Projection, {"company_id": cid, "entity_id": DOC})
    return dict(doc.state or {})


async def test_the_order_record_names_each_lines_variant_and_what_refunds_restocked():
    from celerp.connectors.shopify import _ORDERS, _order_record

    for field in ("variant { legacyResourceId product { legacyResourceId } }", "sku",
                  "refundLineItems", "restockType", "lineItem { id }"):
        assert field in _ORDERS.query, field
    record = _order_record({
        "legacyResourceId": "6001", "name": "#2001",
        "refunds": [{"legacyResourceId": "9101", "refundLineItems": {"nodes": [
            {"quantity": 1, "restockType": "RETURN", "lineItem": {"id": LINE}}]}}],
        "lineItems": {"nodes": [{"id": LINE, "title": "Tee", "quantity": 2, "sku": "TEE-S",
                                 "variant": {"legacyResourceId": "7011", "product": {"legacyResourceId": "701"}}},
                                {"id": "gid://shopify/LineItem/62", "title": "Custom note", "quantity": 1,
                                 "sku": None, "variant": None}]},
    })
    assert [(li["id"], li["product_id"], li["variant_id"], li["sku"]) for li in record["line_items"]] == [
        (LINE, "701", "7011", "TEE-S"), ("gid://shopify/LineItem/62", None, None, None)]
    assert record["refunds"] == [{"id": 9101, "refund_line_items": [
        {"line_item_id": LINE, "quantity": 1, "restock_type": "return"}]}]


async def test_refund_of_51_lines_releases_every_reservation(monkeypatch):
    """A refund that restocks all 51 lines of an order: Shopify answers its lines in two
    pages, and the order the import receives carries every one, so each line's restocked
    quantity equals its quantity and none stays reserved."""
    import json

    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.shopify import ShopifyConnector
    from connector_test_support import shopify_graphql_url

    ctx = ConnectorContext(company_id="test-co", access_token="shpat_x", store_handle="refund-store.myshopify.com")
    imported: list = []

    async def take(company_id, order, first_sync=None):
        imported.append(order)
        return "created"

    async def none(*_a, **_k):
        return []

    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_shopify", take)
    monkeypatch.setattr("celerp.connectors.upsert.draw_shopify_order_stock", none)
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", none)
    done = {"hasNextPage": False, "endCursor": None}
    lines = [{"id": f"gid://shopify/LineItem/{700 + n}", "title": f"Line {n}", "quantity": 2, "sku": f"L-{n}",
              "variant": None} for n in range(51)]
    restocks = [{"quantity": 2, "restockType": "RETURN", "lineItem": {"id": li["id"]}} for li in lines]
    refund = "gid://shopify/Refund/9201"
    node = {"id": "gid://shopify/Order/6101", "legacyResourceId": "6101", "name": "#2101",
            "refunds": [{"id": refund, "legacyResourceId": "9201", "refundLineItems": {
                "nodes": restocks[:50], "pageInfo": {"hasNextPage": True, "endCursor": "r50"}}}],
            "lineItems": {"nodes": lines, "pageInfo": done}, "shippingLines": {"nodes": [], "pageInfo": done}}

    def answer(request):
        body = json.loads(request.content)
        if "orders(" in body["query"]:
            return httpx.Response(200, json={"data": {"orders": {"nodes": [node], "pageInfo": done}}})
        assert body["variables"] == {"id": refund, "after": "r50"}, body
        return httpx.Response(200, json={"data": {"node": {"refundLineItems": {
            "nodes": restocks[50:], "pageInfo": done}}}})

    with respx.mock(assert_all_called=False) as mock:
        mock.post(shopify_graphql_url("refund-store")).mock(side_effect=answer)
        result = await ShopifyConnector.sync_orders.__wrapped__(ShopifyConnector(), ctx)
    assert result.errors is None, result.errors
    [order] = imported
    restocked = {rl["line_item_id"]: rl["quantity"] for r in order["refunds"] for rl in r["refund_line_items"]}
    assert all(restocked.get(li["id"]) == li["quantity"] for li in order["line_items"]), len(restocked)


async def test_sync_lists_an_order_whose_stock_could_not_be_drawn_and_retries_it(monkeypatch):
    """The order imports; its shortage waits on the attention list, and a later run that does
    not read the order again still retries the draw and drops the entry once it is drawn."""
    import httpx
    import respx

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.shopify import ShopifyConnector
    from connector_test_support import shopify_graphql_url

    ctx = ConnectorContext(company_id="test-co", access_token="shpat_x", store_handle="draw-store.myshopify.com")
    imported: list = []
    short = {"6001": ["#2001: TEE-S 2"]}

    async def take(company_id, order, first_sync=None):
        imported.append(str(order["id"]))
        return "created"

    async def draw(company_id, order_id):
        return short.get(order_id, [])

    async def none(*_a, **_k):
        return []

    monkeypatch.setattr("celerp.connectors.upsert.upsert_order_from_shopify", take)
    monkeypatch.setattr("celerp.connectors.upsert.draw_shopify_order_stock", draw)
    monkeypatch.setattr("celerp.connectors.upsert.invoices_awaiting_issue", none)
    node = {"id": "gid://shopify/Order/6001", "legacyResourceId": "6001", "name": "#2001",
            "lineItems": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "shippingLines": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}

    def store(nodes):
        return httpx.Response(200, json={"data": {"orders": {
            "nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}})

    connector = ShopifyConnector()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(shopify_graphql_url("draw-store")).mock(return_value=store([node]))
        first = await ShopifyConnector.sync_orders.__wrapped__(connector, ctx)
    assert first.errors is None and imported == ["6001"]
    entry, = [e for e in first.attention if e.get("stock_draw")]
    assert entry["id"] == "6001" and entry["doc_id"] == DOC and "TEE-S" in str(entry["reason"])

    with respx.mock(assert_all_called=False) as mock:
        mock.post(shopify_graphql_url("draw-store")).mock(return_value=store([]))
        again = await ShopifyConnector.sync_orders.__wrapped__(connector, ctx, attention=first.attention)
    assert [e["id"] for e in again.attention if e.get("stock_draw")] == ["6001"]

    short.clear()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(shopify_graphql_url("draw-store")).mock(return_value=store([]))
        drawn = await ShopifyConnector.sync_orders.__wrapped__(connector, ctx, attention=again.attention)
    assert not [e for e in drawn.attention if e.get("stock_draw")]


@pytest.mark.parametrize("link_only", [True, False], ids=["keep_celerps", "take_the_stores"])
@pytest.mark.parametrize("placed", [-3600, 3600], ids=["before", "after"])
async def test_an_order_of_a_matched_item_draws_celerps_own_count_once(db, placed, link_only):
    """An item with Celerp's own count, matched by SKU to a variant, holds nothing of the store's
    figure: an order placed before the match draws too, once, also after the product is read again."""
    from celerp_inventory.services import upsert_external_product

    cid, read = await seed_company(db, "ShopMatch"), datetime.now(timezone.utc)
    _, root = await upsert_external_product(
        str(cid), platform="woocommerce", product_id="1", variation_id=None, sku="TEE-S", name="Tee",
        quantity=10, seed_quantity=True, link_fields={})
    for again in (0, 60):
        outcome, item = await upsert_external_product(
            str(cid), platform="shopify", product_id="701", variation_id="7011", sku="TEE-S", name="Tee",
            quantity=8, seed_quantity=True, link_only=link_only, read_at=_at(read, again))
        assert (outcome, item) == ("noop" if again else "updated", root)
        assert await _import(cid, _order(created_at=_at(read, placed))) == []
        assert await _held(db, cid) == 2
        assert await _sellable(db, cid, root) == 8


async def test_a_link_moved_to_its_product_keeps_when_the_store_was_read(db):
    """An earlier release kept the link on a lot holding the store's figure. Reading the product
    again moves the link to the product: an order that figure counted still draws nothing."""
    from celerp.events.engine import emit_event

    cid, root, lot = await seed_company(db, "ShopLot"), "item:tee", "item:tee-lot"
    imported = datetime(2026, 3, 1, tzinfo=timezone.utc)
    base = {"sku": "TEE-S", "name": "Tee", "sell_by": "piece"}
    for entity_id, data in ((root, base), (lot, {
            **base, "quantity": 8.0, "lot": True, "parent_item_id": root, "allow_splitting": True,
            "external_links": {"shopify": {"product_id": "701", "variant_id": "7011", "sync_enabled": True}}})):
        event = await emit_event(
            db, company_id=cid, entity_id=entity_id, entity_type="item", event_type="item.created", data=data,
            actor_id=None, location_id=None, source="connector", idempotency_key=entity_id, metadata_={})
        event.ts = imported
    await db.commit()
    from celerp_inventory.services import upsert_external_product

    _, item = await upsert_external_product(
        str(cid), platform="shopify", product_id="701", variation_id="7011", sku="TEE-S", name="Tee",
        quantity=8, seed_quantity=True, read_at=datetime.now(timezone.utc).isoformat())
    assert item == root
    assert await _import(cid, _order(created_at=_at(imported, -3600))) == []
    assert await _sellable(db, cid, root) == 8
    later = {**_order(created_at=_at(imported, 3600)), "id": 6002, "name": "#2002"}
    later["line_items"] = [{**later["line_items"][0], "id": "gid://shopify/LineItem/62"}]
    assert await _import(cid, later) == []
    assert await _sellable(db, cid, root) == 6
