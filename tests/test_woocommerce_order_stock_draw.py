# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A WooCommerce order's goods leave Celerp's stock once. The store's figure a product came in
with leaves out what its open orders took before it was read, so those draw nothing here, and
an order whose goods the store took later draws them."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from sqlalchemy import delete, select

import celerp.connectors.upsert as u
from celerp.connectors.outbound_queue import queued_outbound
from celerp.connectors.sync_runner import attention_entries, run_connector_sync, run_sync
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.models.accounting import UserCompany
from celerp.models.connector_config import ConnectorConfig, OutboundQueue
from celerp.models.projections import Projection
from celerp_docs.doc_service import WooCommerceReconciliationRequired, set_woocommerce_order_reconciled
from celerp_inventory import services as items
from connector_test_support import CONNECTOR_SESSION_TOKEN, connector_session, item_state  # noqa: F401
from test_helpers import make_authed_token
from test_sync_attention_real_import import WOOCOMMERCE, store  # noqa: F401
from test_sync_record_boundary import WOO, _execution, _woo_ctx, _woo_product  # noqa: F401

pytestmark = WOOCOMMERCE
ITEM, DOC = "item:woocommerce:1", "doc:woocommerce:order:900"
BEFORE, AFTER = -3600, 3600


def _at(seconds: int) -> str:
    """A time ``seconds`` from now as WooCommerce states it: in UTC, without a zone."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat("T", "seconds")


def _order(status: str, *, created: int = BEFORE, paid: int | None = None, method: str = "stripe", **fields) -> dict:
    """An order of 2 of product 1, placed and paid that many seconds from now. Tests make it as
    they run: one made while the file loads is in the past by the end of a long run."""
    return {"id": 900, "number": "900", "status": status, "currency": "USD", "total": "10.00", "total_tax": "0",
            "date_created_gmt": _at(created), "date_paid_gmt": None if paid is None else _at(paid),
            "payment_method": method, "shipping_lines": [], "fee_lines": [],
            "line_items": [{"product_id": 1, "variation_id": 0, "sku": "W-1", "name": "One",
                            "quantity": 2, "total": "10.00", "total_tax": "0"}], **fields}


async def _import(store, order: dict) -> str:  # noqa: F811
    try:
        return await u.upsert_order_from_woocommerce(str(store.cid), order)
    finally:
        store.session.expire_all()


async def _doc(store) -> dict:  # noqa: F811
    return (await store.session.get(Projection, {"company_id": store.cid, "entity_id": DOC})).state


async def _sellable(store) -> float:  # noqa: F811
    return (await items.sellable_quantities(store.session, store.cid))[ITEM]


async def _sent(store) -> list[int]:  # noqa: F811
    """The quantities a stock push sends to the store."""
    with respx.mock(assert_all_called=False) as mock:
        put = mock.put(f"{WOO}/products/1").mock(return_value=httpx.Response(200, json={"id": 1}))
        result = await WooCommerceConnector().sync_inventory_out(_woo_ctx(str(store.cid)))
    assert not result.errors, result.errors
    store.session.expire_all()
    return [json.loads(call.request.content)["stock_quantity"] for call in put.calls]


async def _with_eight(store) -> None:  # noqa: F811
    """The store counts 8 of product 1, which already leaves out its open order's 2."""
    store.products = [_woo_product(1, manage_stock=True, stock_quantity=8)]
    result, _ = await store.sync()
    assert result.ok, result.errors
    assert await _sellable(store) == 8


@pytest.mark.parametrize("order", [
    {"status": "processing", "paid": BEFORE},
    {"status": "completed", "paid": BEFORE},
    {"status": "on-hold", "method": "bacs"},
    # Paid after the read, but the store took the goods when the order was placed.
    {"status": "processing", "method": "bacs", "paid": AFTER},
    {"status": "completed", "method": "cod", "paid": AFTER},
], ids=["processing", "completed", "on_hold", "transfer_paid_later", "cash_on_delivery"])
async def test_an_order_the_stores_figure_counts_draws_nothing(store, order):  # noqa: F811
    await _with_eight(store)
    assert await _import(store, _order(**order)) == "created"
    assert await _sellable(store) == 8 and await _sent(store) == [8]
    [line] = (await _doc(store))["line_items"]
    assert line.get("item_id") is None and line["catalog_item_id"] == ITEM


@pytest.mark.parametrize("order", [
    {"status": "processing", "created": AFTER, "paid": AFTER},
    {"status": "on-hold", "created": AFTER, "method": "bacs"},
    {"status": "processing", "paid": AFTER},
], ids=["placed_later", "on_hold_later", "paid_later"])
async def test_an_order_whose_goods_the_store_took_later_draws_them(store, order):  # noqa: F811
    await _with_eight(store)
    assert await _import(store, _order(**order)) == "created"
    assert await _sellable(store) == 6 and await _sent(store) == [6]


async def test_an_order_seen_unpaid_draws_when_it_is_put_on_hold(store):  # noqa: F811
    await _with_eight(store)
    await _import(store, _order("pending"))
    assert await _sellable(store) == 8
    assert await _import(store, _order("on-hold")) == "updated"
    assert await _sellable(store) == 6


async def test_a_counted_order_draws_nothing_when_it_is_paid_and_sent(store):  # noqa: F811
    await _with_eight(store)
    order = _order("on-hold")
    await _import(store, order)
    for status in ("processing", "completed"):
        assert await _import(store, {**order, "status": status, "date_paid_gmt": _at(AFTER)}) == "updated"
        assert await _sellable(store) == 8
    assert (await _doc(store))["finalized"] is True


@pytest.mark.parametrize("first,later", [
    ("on-hold", {"status": "cancelled"}),
    ("processing", {"status": "cancelled"}),
    ("processing", {"status": "refunded", "refunds": [{"id": 5, "total": "-10.00"}]}),
], ids=["unpaid_cancelled", "paid_cancelled", "refunded"])
async def test_goods_of_a_counted_order_back_in_the_store_wait_for_a_person(store, first, later):  # noqa: F811
    """The store has 10 again: Celerp's 8 is not sent over it, and once the person sets the 10
    here and says so, both sides agree."""
    await _with_eight(store)
    order = _order(first, paid=None if first == "on-hold" else BEFORE)
    await _import(store, order)
    for _ in range(2):  # reading it again changes nothing
        with pytest.raises(WooCommerceReconciliationRequired) as held:
            await _import(store, {**order, **later})
        assert await _sellable(store) == 8 and await _sent(store) == []
    await store.count(ITEM, 10)
    await set_woocommerce_order_reconciled(
        store.session, str(store.cid), "900", signature=held.value.signature, reconciled=True, reason=None, actor_id=None)
    await store.session.commit()
    store.session.expire_all()
    assert await _sellable(store) == 10 and await _sent(store) == [10]


async def test_a_counted_order_changed_in_the_store_waits_for_a_person(store):  # noqa: F811
    await _with_eight(store)
    order = _order("on-hold")
    await _import(store, order)
    more = {**order, "total": "15.00", "line_items": [{**order["line_items"][0], "quantity": 3, "total": "15.00"}]}
    with pytest.raises(WooCommerceReconciliationRequired):
        await _import(store, more)
    assert await _sent(store) == []


async def test_the_figure_is_as_old_as_the_stores_answer(store, monkeypatch):  # noqa: F811
    """The products take a while to write: an order paid after the store answered and before the
    product was linked is not in the figure, whatever this computer's clock says."""
    answer = store._woo_products

    def answered_two_hours_ago(request):
        response = answer(request)
        response.headers["Date"] = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        return response

    monkeypatch.setattr(store, "_woo_products", answered_two_hours_ago)
    await _with_eight(store)
    await _import(store, _order("processing", paid=BEFORE))
    assert await _sellable(store) == 6


async def test_orders_of_an_item_with_celerps_own_count_all_draw(store):  # noqa: F811
    """No product read gave the item its quantity: the first order links it, and one placed
    before that link draws its goods too."""
    _, item = await items.upsert_external_product(
        str(store.cid), platform="shopify", product_id="2", variation_id="20", sku="W-1", name="One",
        quantity=9, seed_quantity=True, link_fields={})
    for order_id in (900, 901):
        assert await _import(store, {**_order("processing", paid=BEFORE), "id": order_id, "number": str(order_id)}) == "created"
    assert (await items.sellable_quantities(store.session, store.cid))[item] == 5


async def test_an_order_bound_before_stays_bound(store):  # noqa: F811
    await _with_eight(store)
    await _import(store, _order("on-hold", created=AFTER))
    [bound] = [li["item_id"] for li in (await _doc(store))["line_items"]]
    await _import(store, _order("processing", paid=BEFORE))
    assert [li["item_id"] for li in (await _doc(store))["line_items"]] == [bound]
    assert await _sellable(store) == 6
    assert len((await store.session.scalars(select(Projection).where(
        Projection.company_id == store.cid, Projection.entity_type == "doc"))).all()) == 1


_NOT_MAPPED = {"product_id": 77, "variation_id": 0, "sku": "NOT-HERE", "name": "Other", "quantity": 1,
               "total": "5.00", "total_tax": "0"}


def _with_unmapped() -> dict:
    """An order of 2 of product 1, taken by the store just now, and of a product Celerp does not have."""
    order = _order("processing", created=AFTER, paid=AFTER)
    return {**order, "total": "15.00", "line_items": [*order["line_items"], _NOT_MAPPED]}


async def _run(store, orders, *, status: int = 200, plan: bool = False, sent: list | None = None):  # noqa: F811
    """Orders sync, or the whole ``plan``, with the store answering ``orders``; ``sent`` takes the
    stock quantities the store is given, by product."""
    config = await store.session.scalar(select(ConnectorConfig).where(ConnectorConfig.company_id == str(store.cid)))
    config.entity_directions = {"products": "off", "stock": "outbound", "orders": "inbound", "customers": "off"}
    await store.session.commit()

    def put(request):
        if sent is not None:
            sent.append((request.url.path.rsplit("/", 1)[1], json.loads(request.content)["stock_quantity"]))
        return httpx.Response(200, json={})

    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{WOO}/orders").mock(return_value=httpx.Response(status, json=orders, headers={"X-WP-TotalPages": "1"}))
        mock.put(url__startswith=f"{WOO}/products/").mock(side_effect=put)
        if plan:
            await run_connector_sync(store.connector, str(store.cid), purpose="manual_sync")
        else:
            await run_sync(store.connector, str(store.cid), "orders", purpose="manual_sync")
    store.session.expire_all()
    return await attention_entries(str(store.cid), "woocommerce", "orders")


async def _with_two_products(store) -> None:  # noqa: F811
    store.products = [_woo_product(n, manage_stock=True, stock_quantity=8) for n in (1, 2)]
    result, _ = await store.sync()
    assert result.ok, result.errors


async def test_the_stock_of_an_order_that_did_not_come_in_is_not_sent_until_it_does(store):  # noqa: F811
    await _with_two_products(store)
    sent: list = []
    [entry] = await _run(store, [_with_unmapped()], plan=True, sent=sent)
    # The store sold 2 of product 1 that Celerp still counts; product 2 is not in the order.
    assert sent == [("2", 8)], (entry, sent)
    queued = await WooCommerceConnector().sync_inventory_identity_out(_woo_ctx(str(store.cid)), "1")
    assert queued.skipped == 1 and not queued.errors

    # Another order that comes in does not free the product.
    other = {**_order("processing", created=AFTER, paid=AFTER), "id": 901, "number": "901"}
    sent.clear()
    assert [e["id"] for e in await _run(store, [_with_unmapped(), other], plan=True, sent=sent)] == ["900"]
    assert sent == [("2", 8)]

    # Corrected in the store, it comes in, draws its goods, and the stock goes out again.
    sent.clear()
    assert await _run(store, [_order("processing", created=AFTER, paid=AFTER), other], plan=True, sent=sent) == []
    assert sorted(sent) == [("1", 4), ("2", 8)]


async def test_stock_changed_while_an_order_waited_is_sent_when_it_comes_in(store):  # noqa: F811
    await _with_eight(store)
    await _run(store, [_with_unmapped()])
    company = str(store.cid)
    await store.session.execute(delete(OutboundQueue).where(OutboundQueue.company_id == company))
    await store.session.commit()
    # Still waiting: nothing is queued. Once it comes in, here before it is paid, it is.
    await _run(store, [_with_unmapped()])
    assert await queued_outbound(company, "woocommerce", "inventory") == []
    assert await _run(store, [_order("pending", created=AFTER)]) == []
    assert await queued_outbound(company, "woocommerce", "inventory") == ["1"]


async def test_an_order_dealt_with_by_hand_no_longer_holds_its_stock(store, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("celerp.gateway.state._session_token", CONNECTOR_SESSION_TOKEN)
    company, path = str(store.cid), "/connectors/woocommerce/orders/900/reconciled"
    owner = await store.session.scalar(select(UserCompany.user_id).where(UserCompany.company_id == store.cid))
    headers = {"Authorization": f"Bearer {await make_authed_token(store.session, str(owner), company, 'owner')}",
               "X-Session-Token": CONNECTOR_SESSION_TOKEN}
    await _with_eight(store)
    [entry] = await _run(store, [_with_unmapped()])
    assert await _sent(store) == []
    await store.count(ITEM, 6)
    await store.session.execute(delete(OutboundQueue).where(OutboundQueue.company_id == company))
    await store.session.commit()
    r = await client.post(path, headers=headers, json={"signature": entry["signature"]})
    assert r.status_code == 200 and r.json()["entry"]["reconciled"], r.text
    # What changed while it waited goes out now, not with the next full sync.
    assert await queued_outbound(company, "woocommerce", "inventory") == ["1"]
    assert await _sent(store) == [6]

    # Read again unchanged, it stays marked and is not imported; undone, it holds the stock again.
    [again] = await _run(store, [_with_unmapped()])
    assert again["reconciled"] and await _sent(store) == [6]
    assert await store.session.get(Projection, {"company_id": store.cid, "entity_id": DOC}) is None
    r = await client.delete(path, headers=headers)
    assert r.status_code == 200, r.text
    assert await _sent(store) == []


async def test_an_order_whose_number_is_held_keeps_its_stock_from_being_sent(store):  # noqa: F811
    await _with_eight(store)
    store.session.add(Projection(
        company_id=store.cid, entity_id="doc:WOO-900", entity_type="doc", version=1,
        updated_at=datetime.now(timezone.utc),
        state={"doc_type": "invoice", "ref_id": "WOO-900", "status": "draft"}))
    await store.session.commit()
    [entry] = await _run(store, [_order("processing", created=AFTER, paid=AFTER)])
    assert entry["number_held"] and await _sent(store) == []


async def test_an_order_of_products_not_linked_holds_nothing(store):  # noqa: F811
    await _with_eight(store)
    order = {**_order("processing", created=AFTER, paid=AFTER), "line_items": [_NOT_MAPPED]}
    [entry] = await _run(store, [order])
    assert not entry.get("signature") and await _sent(store) == [8]


async def test_stock_waits_when_the_orders_could_not_be_read(store):  # noqa: F811
    await _with_eight(store)
    sent: list = []
    await _run(store, {"message": "no"}, status=403, plan=True, sent=sent)
    assert sent == []
    await _run(store, [], plan=True, sent=sent)
    assert sent == [("1", 8)]


async def test_the_card_says_the_stock_waits_and_offers_the_mark(store):  # noqa: F811
    from fasthtml.common import to_xml

    from ui.i18n import t
    from ui.routes.settings_connectors import _attention_item

    entry = {"id": "900", "label": "Order 900", "kind": "unwritten", "reason": "No product NOT-HERE.",
             "signature": "s", "stock_held": ["1"]}
    says = t("connectors.attention_stock_held", "en", service="WooCommerce")
    html = to_xml(_attention_item("woocommerce", entry, "en"))
    assert says in html and t("connectors.attention_mark_reconciled", "en") in html
    html = to_xml(_attention_item("woocommerce", {**entry, "reconciled": True}, "en"))
    assert says not in html and t("btn.undo", "en") in html
    assert t("connectors.attention_retried", "en", service="WooCommerce") not in html


async def _matched(store, *, link_only: bool = True) -> str:  # noqa: F811
    """An item Celerp counts 10 of, matched by SKU to a product the store shows 8 of: the store
    has sold 2 already."""
    _, item = await items.upsert_external_product(
        str(store.cid), platform="shopify", product_id="2", variation_id="20", sku="W-1", name="One",
        quantity=10, seed_quantity=True, link_fields={})
    if link_only:
        store.products = [_woo_product(1, manage_stock=True, stock_quantity=8)]
        result, _ = await store.sync()
        assert result.ok, result.errors
    else:
        await items.upsert_external_product(
            str(store.cid), platform="woocommerce", product_id="1", variation_id=None, sku="W-1", name="Store",
            quantity=8, seed_quantity=True, read_at=datetime.now(timezone.utc).isoformat(),
            link_fields={"manage_stock": True}, link_only=False)
    store.session.expire_all()
    assert (await items.sellable_quantities(store.session, store.cid))[item] == 10
    return item


@pytest.mark.parametrize("link_only", [True, False], ids=["keep_celerps", "take_the_stores"])
@pytest.mark.parametrize("order", [
    {"status": "processing", "paid": BEFORE},
    {"status": "on-hold", "method": "bacs"},
    {"status": "processing", "created": AFTER, "paid": AFTER},
], ids=["before", "on_hold_before", "after"])
async def test_an_order_of_a_matched_item_draws_celerps_own_count_once(store, order, link_only):  # noqa: F811
    """The item keeps its own count whichever details are taken, so an order placed before the
    match draws too, once, and what is sent is what is left."""
    item = await _matched(store, link_only=link_only)
    for outcome in ("created", "noop"):
        assert await _import(store, _order(**order)) == outcome
        assert (await items.sellable_quantities(store.session, store.cid))[item] == 8
        assert await _sent(store) == [8]


@pytest.mark.parametrize("matched", [True, False], ids=["own_count", "stores_figure"])
async def test_reading_an_unchanged_product_again_keeps_which_orders_draw(store, matched):  # noqa: F811
    item = await _matched(store) if matched else ITEM
    if not matched:
        await _with_eight(store)
    link = (await item_state(store.session, store.cid, item))["external_links"]["woocommerce"]
    store.changed = store.products
    result, _ = await store.sync()
    assert result.ok, result.errors
    assert (await item_state(store.session, store.cid, item))["external_links"]["woocommerce"] == link
    await _import(store, _order("processing", paid=BEFORE))
    assert (await items.sellable_quantities(store.session, store.cid))[item] == 8


@pytest.mark.parametrize("where", ["billing", "line", "note"])
async def test_an_order_with_a_nul_character_comes_in_and_stock_is_sent(store, where):  # noqa: F811
    await _with_two_products(store)
    odd = _order("processing", created=AFTER, paid=AFTER)
    odd["billing"] = {"first_name": "Ann", "last_name": "L\x00ee" if where == "billing" else "Lee",
                      "email": "ann@example.com"}
    if where == "line":
        odd["line_items"][0]["name"] = "O\x00ne"
    if where == "note":
        odd["customer_note"] = "Hel\x00lo"
    sent: list = []
    assert await _run(store, [odd], plan=True, sent=sent) == []
    assert sorted(sent) == [("1", 6), ("2", 8)]
