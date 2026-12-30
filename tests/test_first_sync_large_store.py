# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The first sync of a large store can be previewed and started: the work grows with the
number of store products, not with its square, the page shows that it is working while the
store is read, and Start waits as long as the preview does. Each store product is matched
to the same item, whatever the size of the catalog it is looked up in."""
from __future__ import annotations

import asyncio
import html
import random
import re
import sys
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, insert, text
from sqlalchemy.engine import Engine

from connector_test_support import add_item, connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401

pytestmark = pytest.mark.asyncio

STORES = {"shopify": "test-store.myshopify.com", "woocommerce": "https://store.example.com"}


def _product(n: int, sku: str, *, product_id: str | None = None, variation_id: str | None = None):
    from celerp.connectors.base import RemoteProduct

    product_id = product_id or str(100000 + n)
    return RemoteProduct(key=f"{product_id}:{variation_id}" if variation_id else product_id, product_id=product_id,
                         variation_id=variation_id, sku=sku, name=sku, description=None, price=5.0,
                         modified=None, stock=3.0)


def _sku(n: int) -> str:
    return f"SKU-{n:06d}"


@pytest.fixture
def store(store_owner, signed_in_to_cloud, monkeypatch):
    """Connect ``platform`` to a store that holds ``products`` and has no orders. The store
    answers at once unless ``answer`` says otherwise, so only Celerp's own work counts."""
    from celerp.connectors import registry
    from celerp.connectors.base import ConnectorContext

    monkeypatch.setattr("celerp.connectors.sync_runner.execute_first_sync", AsyncMock())

    async def _connect(platform: str, products: list, answer=None) -> dict:
        monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
            side_effect=lambda cid, *_a, **_k: ConnectorContext(
                company_id=str(cid), access_token="ck:cs", store_handle=STORES[platform])))

        async def _products(self, ctx):
            if answer is not None:
                await answer()
            return list(products)

        connector = registry.get(platform)
        monkeypatch.setattr(type(connector), "preview_products", _products)
        monkeypatch.setattr(type(connector), "preview_orders", AsyncMock(return_value=[]))
        directions = {k: "off" for k in connector.entity_flows} | {"products": "both", "stock": "outbound"}
        await connected(store_owner.cid, platform, directions, first_sync="pending")
        return directions

    return _connect


async def _catalog(engine, company_id: str, n: int, *, state=lambda i: {}, restored: bool = False) -> None:
    """``n`` items as a person's create leaves them, written in bulk; ``restored`` ones were
    switched off by a company restore."""
    from celerp.models.ledger import LedgerEntry
    from celerp.models.projections import Projection

    cid = uuid.UUID(company_id)
    async with maker(engine)() as s:
        first = {"sku": _sku(0), **state(0)}
        await add_item(s, company_id, "item:mine-0", first.pop("sku"), sale_price=5, quantity=3, **first)
        row = await s.get(Projection, (cid, "item:mine-0"))
        generated = {c.name for c in Projection.__table__.columns if c.computed is not None}
        base = {c.key: getattr(row, c.key) for c in Projection.__mapper__.column_attrs if c.key not in generated}
        switch = {"is_sync_to_shopify": False} if restored else {}
        items = [{**base, **switch, "entity_id": f"item:mine-{i}",
                  "state": {**base["state"], "sku": _sku(i), "name": _sku(i), **state(i)}} for i in range(1, n)]
        for a in range(0, len(items), 500):
            await s.execute(insert(Projection), items[a:a + 500])
        if restored:
            row.is_sync_to_shopify = False
            await s.execute(insert(LedgerEntry), [dict(
                company_id=cid, entity_id=f"item:mine-{i}", entity_type="item", event_type="shop.sync.disabled",
                data={}, source="restore", idempotency_key=f"company-restore:shop-sync-off:item:mine-{i}",
                metadata_={}) for i in range(n)])
        await s.commit()
        await s.execute(text("ANALYZE"))
        await s.commit()


async def _preview(store_owner, platform: str) -> dict:
    r = await store_owner.api.get(f"/connectors/{platform}/first-sync/preview",
                                  headers={"Authorization": f"Bearer {store_owner.tok}"})
    assert r.status_code == 200, r.text[:300]
    return r.json()


@contextmanager
def _work():
    """The statements sent on any connection, the rows they gave back and the Python calls made in the block."""
    done = {"statements": 0, "rows": 0, "calls": 0}

    def _statement(conn, cursor, *_a):
        done["statements"] += 1
        done["rows"] += max(cursor.rowcount, 0)

    def _call(_frame, what, _arg):
        if what == "call":
            done["calls"] += 1

    event.listen(Engine, "after_cursor_execute", _statement)
    profiler = sys.getprofile()
    sys.setprofile(_call)
    try:
        yield done
    finally:
        sys.setprofile(profiler)
        event.remove(Engine, "after_cursor_execute", _statement)


def _linked(platform: str):
    return lambda i: {"external_links": {platform: {"product_id": str(100000 + i), "sync_enabled": True}}}


# What the catalog holds beside the store's products: (platform, items' state, restored, the list each lands in).
HISTORIES = {
    "matched_by_sku": ("shopify", lambda i: {}, False, "matches"),
    "after_a_restore": ("shopify", lambda i: {}, True, "matches"),
    "linked_before": ("shopify", _linked("shopify"), False, "matches"),
    "woocommerce": ("woocommerce", lambda i: {}, False, "matches"),
    "all_new_to_celerp": ("shopify", lambda i: {"sku": f"MINE-{i:06d}"}, False, "new"),
    "linked_to_other_products": (
        "woocommerce", lambda i: {"external_links": {"woocommerce": {"product_id": f"9{i:06d}"}}}, False, "problems"),
}


@pytest.mark.parametrize("small, large, history", [
    (200, 2000, "matched_by_sku"), *((100, 1000, h) for h in HISTORIES if h != "matched_by_sku")],
    ids=lambda v: str(v))
async def test_the_preview_works_in_proportion_to_the_store(store_owner, store, real_engine, small, large, history):
    from celerp.models.projections import Projection

    platform, state, restored, lands = HISTORIES[history]
    products = [_product(i, _sku(i)) for i in range(small)]
    await store(platform, products)
    took = {}
    for size in (small, large):
        products[:] = [_product(i, _sku(i)) for i in range(size)]
        async with real_engine.begin() as conn:
            await conn.execute(Projection.__table__.delete().where(Projection.entity_id.like("item:mine-%")))
            await conn.execute(text("DELETE FROM ledger WHERE entity_id LIKE 'item:mine-%'"))
        await _catalog(real_engine, store_owner.cid, size, state=state, restored=restored)
        with _work() as took[size]:
            seen = await _preview(store_owner, platform)
        assert len(seen[lands]) == size
    grown = {k: took[large][k] - took[small][k] for k in took[small]}
    assert grown["statements"] <= (large - small) / 20, took
    # Ten times the store: ten times the rows and the steps, with room to spare, not a hundred.
    for kind in ("rows", "calls"):
        assert took[large][kind] <= 2.5 * (large / small) * took[small][kind], took


def _follows(page: str) -> str | None:
    """The address the page asks by itself for the preview it is still waiting for."""
    for tag in re.findall(r"<[a-z]+ [^>]*hx-get=[^>]*>", page):
        url, trigger = (re.search(rf'{a}="([^"]*)"', tag) for a in ("hx-get", "hx-trigger"))
        if url and trigger and "first-sync" in url[1] and re.search(r"\b(load|every)\b", trigger[1]):
            return html.unescape(url[1])
    return None


async def _shown(ui, platform: str) -> str:
    """The preview's version once the page shows it, following the page while it waits."""
    url = f"/settings/connectors/{platform}/first-sync"
    while True:
        page = await ui.get(url, headers={} if url.endswith("first-sync") else {"HX-Request": "true"})
        found = re.search(r'name="preview_version" value="([0-9a-f]{64})"', page.text)
        if found:
            return found[1]
        url = _follows(page.text)
        assert url, "the page shows neither the preview nor that it is coming: " + " ".join(
            re.findall(r'class="flash[^>]*>([^<]*)', page.text))
        await asyncio.sleep(0.2)


@pytest_asyncio.fixture
async def page_waits(store_owner):
    """The page's calls to the API give up after their own time limit, as they do between two
    processes, with the time divided by ``scale``; the API goes on with what it was asked."""
    from celerp.main import app

    waits, running = {"scale": 1}, set()

    class _Api(httpx.ASGITransport):
        async def handle_async_request(self, request):
            answer = asyncio.ensure_future(super().handle_async_request(request))
            running.add(answer)
            if "first-sync" not in request.url.path:
                return await answer
            try:
                return await asyncio.wait_for(
                    asyncio.shield(answer), request.extensions["timeout"]["read"] / waits["scale"])
            except asyncio.TimeoutError:
                raise httpx.ReadTimeout("", request=request) from None

    def _client(token, timeout=10.0):
        return httpx.AsyncClient(transport=_Api(app=app), base_url="http://test", timeout=timeout,
                                 headers={"Authorization": f"Bearer {token}"}, follow_redirects=True)

    # A patch of its own, undone before the one store_owner made on the same name. monkeypatch is
    # undone after that one, and would leave store_owner's client in place for every later test.
    with patch("ui.api_client._client", _client):
        yield waits
    for answer in running:
        answer.cancel()
    await asyncio.gather(*running, return_exceptions=True)


async def _start(ui, platform: str, version: str):
    """The last answer to Start, following the page while it says that it is still working."""
    r = await ui.post(f"/settings/connectors/{platform}/first-sync",
                      data={"match": "keep", "preview_version": version}, headers={"HX-Request": "true"})
    while "HX-Redirect" not in r.headers and (url := _follows(r.text)):
        await asyncio.sleep(0.2)
        r = await ui.get(url, headers={"HX-Request": "true"})
        if 'name="preview_version" value="' in r.text:
            break
    return r


async def _state(engine, cid: str, platform: str) -> str:
    from celerp.models.connector_first_sync import ConnectorFirstSync

    async with maker(engine)() as s:
        return (await s.get(ConnectorFirstSync, (cid, platform))).state


@pytest.mark.timeout(300)
async def test_a_store_of_5000_variants_is_previewed_and_started_from_its_page(
        store_owner, store, real_engine, page_waits):
    n = 5000
    await _catalog(real_engine, store_owner.cid, n)
    await store("shopify", [_product(i, _sku(i)) for i in range(n)])
    version = await asyncio.wait_for(_shown(store_owner.ui, "shopify"), 180)
    r = await _start(store_owner.ui, "shopify", version)
    assert r.headers.get("HX-Redirect") == "/settings/connectors/shopify", r.text
    assert await _state(real_engine, store_owner.cid, "shopify") == "starting"


@pytest.mark.parametrize("platform", list(STORES))
@pytest.mark.parametrize("seconds", [2, 40])
async def test_start_waits_for_a_store_the_preview_waited_for(
        store_owner, store, real_engine, page_waits, platform, seconds):
    """The store needs ``seconds`` to list its products, each time it is asked."""
    page_waits["scale"] = 10
    await store(platform, [_product(1, _sku(1))], answer=lambda: asyncio.sleep(seconds / 10))
    version = await asyncio.wait_for(_shown(store_owner.ui, platform), 60)
    r = await _start(store_owner.ui, platform, version)
    assert r.headers.get("HX-Redirect") == f"/settings/connectors/{platform}", r.text
    assert await _state(real_engine, store_owner.cid, platform) == "starting"


@pytest.mark.parametrize("platform", list(STORES))
async def test_the_page_shows_it_is_working_while_the_store_is_read(store_owner, store, platform):
    answered = asyncio.Event()
    await store(platform, [_product(1, _sku(1))], answer=answered.wait)
    opened = asyncio.ensure_future(store_owner.ui.get(f"/settings/connectors/{platform}/first-sync"))
    done, _ = await asyncio.wait({opened}, timeout=15)
    answered.set()
    page = (await opened).text
    assert done, "nothing is shown until the store has answered"
    assert _follows(page), "the page does not go on to the preview by itself"
    assert 'name="preview_version" value="' not in page  # nothing to start yet
    await asyncio.wait_for(_shown(store_owner.ui, platform), 60)


async def test_a_store_changed_since_the_preview_is_not_started(store_owner, store, real_engine):
    """However the preview is kept or read again, Start compares it with the store as it is now."""
    products = [_product(1, _sku(1))]
    await store("shopify", products)
    version = await _shown(store_owner.ui, "shopify")
    products.append(_product(2, _sku(2)))
    r = await _start(store_owner.ui, "shopify", version)
    assert "HX-Redirect" not in r.headers
    assert await _state(real_engine, store_owner.cid, "shopify") == "pending"


# One store product and the items around it, by the rule: the item linked to exactly this
# product first, else the one product item with its SKU (case and outer blanks ignored);
# two of either cannot link, nor can an item another live store product holds. Each case
# gives (the store's SKU, {item: its SKU and state}, the item it matches | "new" | "problem").
def _cases(platform: str, n: int, pid: str, vid: str) -> dict:
    variant = "variant_id" if platform == "shopify" else "variation_id"
    here = {"external_links": {platform: {"product_id": pid, variant: vid, "sync_enabled": True}}}
    sibling = {"external_links": {platform: {"product_id": pid, variant: vid + "9", "sync_enabled": True}}}
    other = {"external_links": {platform: {"product_id": pid + "9", variant: vid}}}
    gone = {"external_links": {platform: {"product_id": pid + "9", variant: vid, "remote_deleted": True}}}
    elsewhere = {"external_links": {("woocommerce" if platform == "shopify" else "shopify"): {"product_id": pid}}}
    return {
        "link_before_sku": (f"A-{n}", {"x": (f"OLD-{n}", here), "y": (f"A-{n}", {})}, "x"),
        "link_of_an_older_release": (f"B-{n}", {"x": (f"OLD-{n}", {"idempotency_key": f"{platform}:{pid}:{vid}"})}, "x"),
        "a_sibling_variant_is_linked": (f"C-{n}", {"x": (f"OLD-{n}", sibling)}, "new"),
        "case_and_blanks": (f"  dE-{n} ", {"x": (f"De-{n}\t", {})}, "x"),
        "sharp_s": (f"Größe-{n}", {"x": (f"GRÖSSE-{n}", {})}, "x"),
        "quote_and_backslash": (f'5" \\ {n}', {"x": (f'5" \\ {n}', {})}, "x"),
        "percent_and_underscore": (f"F_%{n}", {"x": (f"F_%{n}", {}), "y": (f"FAB{n}", {})}, "x"),
        "one_sku_inside_another": (f"G-{n}", {"x": (f"XG-{n}", {}), "y": (f"G-{n}X", {})}, "new"),
        "two_items_one_sku": (f"H-{n}", {"x": (f"H-{n}", {}), "y": (f"h-{n}", {})}, "problem"),
        "two_items_one_link": (f"I-{n}", {"x": (f"I-{n}", here), "y": (f"OLD-{n}", here)}, "problem"),
        "held_by_another_product": (f"J-{n}", {"x": (f"J-{n}", other)}, "problem"),
        "held_by_a_deleted_product": (f"K-{n}", {"x": (f"K-{n}", gone)}, "x"),
        "linked_in_the_other_store": (f"L-{n}", {"x": (f"L-{n}", elsewhere)}, "x"),
        "a_lot_beside_its_product": (
            f"M-{n}", {"x": (f"M-{n}", {}), "y": (f"M-{n}", {"catalog_item_id": f"item:{n}-x"})}, "x"),
        "only_a_split_off_lot": (f"N-{n}", {"x": (f"N-{n}", {"split_from": "item:gone"})}, "new"),
        "nothing_like_it": (f"O-{n}", {}, "new"),
    }


@pytest.mark.parametrize("platform", list(STORES))
@pytest.mark.parametrize("seed", range(6))
async def test_each_product_matches_the_item_it_would_alone(store_owner, store, real_engine, platform, seed):
    rnd = random.Random(seed)
    names = list(_cases(platform, 0, "1", "1"))
    drawn = names + rnd.choices(names, k=24)
    rnd.shuffle(drawn)
    products, expected = [], {}
    async with maker(real_engine)() as s:
        for n, name in enumerate(drawn, start=1):
            pid, vid = str(7000 + n), str(8000 + n)
            sku, items, match = _cases(platform, n, pid, vid)[name]
            for which in rnd.sample(sorted(items), len(items)):
                item_sku, state = items[which]
                await add_item(s, store_owner.cid, f"item:{n}-{which}", item_sku, sale_price=5, quantity=3, **state)
            product = _product(n, sku, product_id=pid, variation_id=vid)
            products.append(product)
            expected[product.key] = (name, f"item:{n}-{match}" if match in items else match)
    await store(platform, products)
    seen = await _preview(store_owner, platform)
    got = {**{r["key"]: r["entity_id"] for r in seen["matches"]}, **{r["key"]: "new" for r in seen["new"]},
           **{r["key"]: "problem" for r in seen["problems"]}}
    assert {k: (expected[k][0], v) for k, v in got.items()} == expected
