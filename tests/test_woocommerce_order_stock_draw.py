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
from sqlalchemy import select

import celerp.connectors.upsert as u
from celerp.connectors.woocommerce import WooCommerceConnector
from celerp.models.projections import Projection
from celerp_docs.doc_service import WooCommerceReconciliationRequired, set_woocommerce_order_reconciled
from celerp_inventory import services as items
from connector_test_support import connector_session, item_state  # noqa: F401
from test_sync_attention_real_import import WOOCOMMERCE, store  # noqa: F401
from test_sync_record_boundary import WOO, _execution, _woo_ctx, _woo_product  # noqa: F401

pytestmark = WOOCOMMERCE
ITEM, DOC = "item:woocommerce:1", "doc:woocommerce:order:900"
BEFORE, AFTER = -3600, 3600


def _at(seconds: int) -> str:
    """A time ``seconds`` from now as WooCommerce states it: in UTC, without a zone."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat("T", "seconds")


def _order(status: str, *, created: int = BEFORE, paid: int | None = None, method: str = "stripe", **fields) -> dict:
    """An order of 2 of product 1, placed and paid that many seconds from now."""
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
    _order("processing", paid=BEFORE),
    _order("completed", paid=BEFORE),
    _order("on-hold", method="bacs"),
    # Paid after the read, but the store took the goods when the order was placed.
    _order("processing", method="bacs", paid=AFTER),
    _order("completed", method="cod", paid=AFTER),
], ids=["processing", "completed", "on_hold", "transfer_paid_later", "cash_on_delivery"])
async def test_an_order_the_stores_figure_counts_draws_nothing(store, order):  # noqa: F811
    await _with_eight(store)
    assert await _import(store, order) == "created"
    assert await _sellable(store) == 8 and await _sent(store) == [8]
    [line] = (await _doc(store))["line_items"]
    assert line.get("item_id") is None and line["catalog_item_id"] == ITEM


@pytest.mark.parametrize("order", [
    _order("processing", created=AFTER, paid=AFTER),
    _order("on-hold", created=AFTER, method="bacs"),
    _order("processing", paid=AFTER),
], ids=["placed_later", "on_hold_later", "paid_later"])
async def test_an_order_whose_goods_the_store_took_later_draws_them(store, order):  # noqa: F811
    await _with_eight(store)
    assert await _import(store, order) == "created"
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
