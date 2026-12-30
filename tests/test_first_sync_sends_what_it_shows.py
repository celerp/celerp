# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A first sync sends a store nothing its preview did not show. For every item that leads
to a store product, by its link, by the link of an older release or by its SKU, the product
values and the count the store is sent are the ones the preview put beside the store's own."""
from __future__ import annotations

import asyncio
import json
import random
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import respx

from celerp.services import background
from connector_test_support import add_item, connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import _settled, store_owner  # noqa: F401
from test_shopify_graphql_connector import GRAPHQL, _conn, _gid, _graphql_store, _variant

pytestmark = pytest.mark.asyncio

WOO = "https://store.example.com/wp-json/wc/v3"
WOO_FIELD = {"sku": "sku", "description": "description", "regular_price": "sale_price", "name": "name",
             "images": "images", "stock_quantity": "stock"}
BOTH_WAYS = {"products": "both", "stock": "outbound"}
OUT_ONLY = {"products": "outbound", "stock": "outbound"}


def _image(n) -> dict:
    return {"files": [{"id": f"f{n}", "mime": "image/png", "is_hero": True, "filename": f"p{n}.png",
                       "url": f"/files/p{n}.png"}]}


def _same(theirs, value) -> bool:
    """Whether a value sent is the one the store has, which changes nothing there."""
    try:
        return float(theirs) == float(value)
    except (TypeError, ValueError):
        return theirs == value


@pytest_asyncio.fixture
async def shops(store_owner, real_engine, monkeypatch, signed_in_to_cloud):
    """Celerp's side of a connection waiting for its first sync."""
    from celerp.connectors import registry
    from celerp.connectors.base import ConnectorContext

    cid, headers = store_owner.cid, {"Authorization": f"Bearer {store_owner.tok}"}
    monkeypatch.setattr("celerp.connectors.webhook_reconcile.reconcile_webhooks", AsyncMock())
    monkeypatch.setattr("celerp.services.attachments.company_file_size", AsyncMock(return_value=100))
    monkeypatch.setattr("celerp.services.relay_share.mint_media_url", AsyncMock(
        return_value="https://media.example.com/p.png"))

    async def connect(platform: str, handle: str, directions: dict) -> dict:
        monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", AsyncMock(
            side_effect=lambda c, *_a, **_k: ConnectorContext(
                company_id=str(c), access_token="ck:cs", store_handle=handle)))
        chosen = {k: directions.get(k, "off") for k in registry.get(platform).entity_flows}
        await connected(cid, platform, chosen, first_sync="pending")
        return chosen

    async def add(entity_id: str, sku: str, **fields) -> None:
        async with maker(real_engine)() as s:
            await add_item(s, cid, entity_id, sku, **fields)

    async def start(platform: str, directions: dict, match: str) -> dict:
        """The first sync from its preview, which is returned."""
        seen = await store_owner.api.get(f"/connectors/{platform}/first-sync/preview", headers=headers)
        assert seen.status_code == 200, seen.text
        before = set(background._BG_TASKS)
        r = await store_owner.api.post(f"/connectors/{platform}/first-sync", headers=headers, json={
            "directions": directions, "match": match, "preview_version": seen.json()["version"]})
        assert r.status_code == 200, r.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 60)
        return seen.json()

    return SimpleNamespace(connect=connect, add=add, start=start)


def _woo_product(n: int, sku: str = "", **fields) -> dict:
    return {"id": n, "sku": sku, "name": "Ring", "description": "store text", "regular_price": "50", "price": "50",
            "manage_stock": True, "stock_quantity": 4, "status": "publish", "type": "simple", "images": [], **fields}


@pytest_asyncio.fixture
async def woo(shops, monkeypatch):
    """A WooCommerce store: ``products`` (a variable one lists its ``variants``), ``binned``
    ones it still answers for by id but no longer lists, variable ones whose variations it
    ``refused`` to list, and what it was sent: (product, field, value)."""
    products, binned, refused, sent = [], [], set(), []
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def lookup(host, *a, **k):
        return [(2, 1, 6, "", ("93.184.216.34", 443))] if host == "store.example.com" else await real(host, *a, **k)

    monkeypatch.setattr(loop, "getaddrinfo", lookup, raising=False)

    def held(path: str) -> tuple[str, dict]:
        """The key and record of the product or variation at ``path``."""
        pid, _, vid = path.partition("/variations/")
        product = next(p for p in products + binned if str(p.get("id")) == pid)
        return (f"{pid}:{vid}", next(v for v in product["variants"] if str(v["id"]) == vid)) if vid else (pid, product)

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path.partition("/products")[2].strip("/")
        body = json.loads(request.content or b"{}")
        if path.endswith("batch"):
            inside = path.removesuffix("batch").strip("/")
            rows = body.get("update") or []
            for row in rows:
                take(f"{inside}/{row['id']}" if inside else str(row["id"]), row)
            return httpx.Response(200, json={"update": rows})
        if request.method == "GET":
            if path.endswith("variations") and int(path.partition("/")[0]) in refused:
                return httpx.Response(403, json={"code": "rest_forbidden", "message": "Not allowed"})
            if not path or path.endswith("variations"):
                rows = products if not path else held(path.removesuffix("/variations"))[1]["variants"]
                return httpx.Response(200, json=rows if request.url.params.get("page", "1") == "1" else [])
            return httpx.Response(200, json=held(path)[1])
        return httpx.Response(200, json=take(path, body))

    def take(path: str, body: dict) -> dict:
        key, record = held(path)
        for name, value in body.items():
            if name in WOO_FIELD and not _same(record.get(name), value):
                sent.append((key, WOO_FIELD[name], value))
        record.update({k: v for k, v in body.items() if k != "images"})
        return record

    async def start(match: str = "keep", directions: dict = BOTH_WAYS) -> dict:
        chosen = await shops.connect("woocommerce", "https://store.example.com", directions)
        return await shops.start("woocommerce", chosen, match)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(url__regex=re.escape(WOO) + "/products.*").mock(side_effect=answer)
        yield SimpleNamespace(platform="woocommerce", products=products, binned=binned, refused=refused, sent=sent,
                              add=shops.add, start=start)


@pytest_asyncio.fixture
async def shopify(shops, monkeypatch):
    """A Shopify store: ``products`` as {id: {variant id: its values}} and what it was sent:
    (variant, field, value). A product's title and description go to its only variant's."""
    import test_shopify_graphql_connector as store_data
    from celerp.connectors.shopify import ShopifyConnector

    products, sent, held, nodes = {}, [], {}, {}

    def put(key: str, name: str, value) -> None:
        pid, _, vid = key.partition(":")
        variant = products[int(pid)][int(vid)]
        if not _same({"name": "Ring", "sale_price": variant["price"]}.get(name), value):
            sent.append((key, name, value))

    def tail(gid) -> str:
        return str(gid).rpartition("/")[2]

    def only(pid: str) -> str:
        return f"{pid}:{next(iter(products[int(pid)]))}"

    async def media(self, ctx, client, item, files, link, gid, *_a):
        if files:
            put(only(tail(gid)), "images", files)
        return {}

    monkeypatch.setattr(ShopifyConnector, "_push_media", media)

    async def start(match: str = "keep", directions: dict = BOTH_WAYS) -> dict:
        rows = []
        for pid, variants in products.items():
            row = []
            for vid, v in variants.items():
                inventory, place = _gid("InventoryItem", 2000 + vid), _gid("Location", 999)
                held[(inventory, place)] = v["stock"]
                nodes[_gid("ProductVariant", vid)] = {**_variant(vid - 1000), "id": _gid("ProductVariant", vid)}
                row.append({"id": _gid("ProductVariant", vid), "legacyResourceId": str(vid),
                            "title": v.get("title", "Default Title"), "sku": v["sku"], "price": v["price"],
                            "updatedAt": "2026-11-02T10:00:00Z", "inventoryQuantity": v["stock"],
                            "inventoryItem": {"id": inventory, "tracked": True, "inventoryLevels": _conn(
                                [{"stockedAt": {"id": place}}])}})
            rows.append({"id": _gid("Product", pid), "legacyResourceId": str(pid), "title": "Ring",
                         "updatedAt": "2026-11-01T10:00:00Z", "media": _conn([]), "variants": _conn(row)})
        monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_1", rows)
        monkeypatch.setattr(store_data, "GQL_PRODUCTS_PAGE_2", [])
        chosen = await shops.connect("shopify", "test-store.myshopify.com", directions)
        before = dict(held)
        seen = await shops.start("shopify", chosen, match)
        for (inventory, _), count in held.items():
            if count != before.get((inventory, _)):
                vid = int(tail(inventory)) - 2000
                put(f"{next(p for p, vs in products.items() if vid in vs)}:{vid}", "stock", count)
        return seen

    inner = _graphql_store([], held=held, stock_nodes=nodes)

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        query, variables = body.get("query", ""), body.get("variables") or {}
        if "productVariantsBulkUpdate" in query:
            for row in variables["variants"]:
                put(f"{tail(variables['productId'])}:{tail(row['id'])}", "sale_price", row["price"])
            return httpx.Response(200, json={"data": {"productVariantsBulkUpdate": {"userErrors": []}}})
        if "productUpdate" in query:
            product = variables["product"]
            for name, field in (("title", "name"), ("descriptionHtml", "description")):
                if name in product:
                    put(only(tail(product["id"])), field, product[name])
            return httpx.Response(200, json={"data": {"productUpdate": {
                "product": {"id": product["id"]}, "userErrors": []}}})
        if "hasOnlyDefaultVariant" in query and "product(" in query:
            return httpx.Response(200, json={"data": {"product": {
                "hasOnlyDefaultVariant": len(products[int(tail(variables["id"]))]) == 1}}})
        return inner(request)

    with respx.mock(assert_all_called=False) as mock:
        mock.post(GRAPHQL).mock(side_effect=answer)
        yield SimpleNamespace(platform="shopify", products=products, sent=sent, add=shops.add, start=start)


def _said(key: str, field: str, value) -> tuple:
    """A value as a person reads it, so that 9, 9.0 and "9.00" are one price."""
    if field == "images":
        return key, field, True
    return key, field, float(value) if field in ("sale_price", "stock") else value


def _sent(store) -> set:
    return {_said(*change) for change in store.sent}


def _shown(preview: dict) -> set:
    """What the preview says the store would be sent: Celerp's side of every difference, a
    text that is blank in Celerp included, a value Celerp does not have left out."""
    shown = set()
    for row in preview["matches"]:
        shown |= {_said(row["key"], k, mine) for k, (mine, _) in row["differences"].items() if mine is not None}
        if row["stock_change"]:
            shown.add(_said(row["key"], "stock", row["stock_change"]["celerp"]))
    return shown


def _taken(store, shown: set) -> set:
    """Of ``shown`` what the store has a place for: a variation has no name of its own there,
    nor has a Shopify variant with siblings a name or description, nor any a SKU to be sent
    to, and a SKU an older release made up from the product's id is Celerp's alone. No store
    is sent a blank name or SKU, nor Shopify a blank description."""
    def shared(key: str) -> bool:
        return store.platform == "shopify" and len(store.products[int(key.partition(":")[0])]) > 1

    return {(key, field, value) for key, field, value in shown
            if not (field == "sku" and (store.platform == "shopify" or value == "WC-" + key.replace(":", "-")))
            and not (field == "name" and store.platform == "woocommerce" and ":" in key)
            and not (field in ("name", "description") and shared(key))
            and not (value == "" and (field != "description" or store.platform == "shopify"))}


def _link(platform: str, product: int, variant: int | None = None, agreed: dict | None = None) -> dict:
    """A link of an earlier connection; ``agreed`` are the store's values it last agreed on."""
    from celerp.services.field_fingerprints import LINK_KEY, fingerprint

    link = {"product_id": str(product), "sync_enabled": True, "manage_stock": True}
    if variant:
        link["variant_id" if platform == "shopify" else "variation_id"] = str(variant)
    if agreed is not None:
        link[LINK_KEY] = {k: fingerprint(v) for k, v in agreed.items()}
    return {"external_links": {platform: link}}


# Celerp's own values, each unlike the store's "Ring", "store text", 50.00 and 4 in stock.
MINE = {"name": "Mine", "description": "mine", "sale_price": 9, "quantity": 1}
SAME = {"name": "Ring", "description": "store text", "sale_price": 50, "quantity": 4}
AGREED = {"sku": "S-1", "name": "Ring", "description": "store text", "sale_price": 50.0}


def _of(key: str, **values) -> set:
    return {_said(key, k, v) for k, v in values.items()}


ALL_MINE = {"name": "Mine", "description": "mine", "sale_price": 9, "stock": 1}
VARIABLE = {"type": "variable", "variants": [_woo_product(31)]}

# (the store's products, Celerp's items: id, SKU and fields, what differs and would be sent)
WOO_HIDDEN = {
    "imported_without_sku_by_an_older_release": (
        [_woo_product(1)], [("a", "WC-1", {**SAME, "sale_price": 45, "idempotency_key": "woocommerce:1"})],
        _of("1", sale_price=45)),
    "linked_before": ([_woo_product(1)], [("a", "R-1", {**MINE, **_link("woocommerce", 1)})],
                      _of("1", sku="R-1", **ALL_MINE)),
    "linked_and_agreed": (
        [_woo_product(1)], [("a", "R-1", {**MINE, **_link("woocommerce", 1, agreed={**AGREED, "sku": ""})})],
        _of("1", sku="R-1", **ALL_MINE)),
    "only_an_image": (
        [_woo_product(1)], [("a", "WC-1", {**SAME, **_image(1), "idempotency_key": "woocommerce:1"})],
        _of("1", images=1)),
    "only_the_count": (
        [_woo_product(1)], [("a", "WC-1", {**SAME, "quantity": 9, **_link("woocommerce", 1, agreed={
            **AGREED, "sku": "WC-1"})})], _of("1", stock=9)),
    "a_variation": (
        [_woo_product(3, "P-3", **VARIABLE)],
        [("a", "R-3", {**MINE, "name": "Ring", **_link("woocommerce", 3, 31)})],
        _of("3:31", sku="R-3", description="mine", sale_price=9, stock=1)),
    "a_variation_imported_by_an_older_release": (
        [_woo_product(3, "P-3", **VARIABLE)],
        [("a", "WC-3-31", {**SAME, "sale_price": 45, "idempotency_key": "woocommerce:3:31"})],
        _of("3:31", sale_price=45)),
}


async def _fill(woo, products: list, items: list) -> None:
    woo.products += [json.loads(json.dumps(p)) for p in products]
    for entity_id, sku, fields in items:
        await woo.add(f"item:{entity_id}", sku, **fields)


@pytest.mark.parametrize("match", ["keep", "take"])
@pytest.mark.parametrize("history", list(WOO_HIDDEN))
async def test_woocommerce_product_without_a_sku_is_sent_nothing_unseen(woo, history, match):
    """The store's product has no SKU and an item of Celerp is linked to it: what goes to it
    is shown, or stays. Kept values are either all sent or none is."""
    products, items, differs = WOO_HIDDEN[history]
    await _fill(woo, products, items)
    preview = await woo.start(match)
    sent = _sent(woo)
    assert sent <= _shown(preview), {"sent": sent, "no_sku": preview["no_sku"], "matches": preview["matches"]}
    assert sent <= differs
    if match == "keep":
        assert sent in (set(), differs)
        assert _taken(woo, _shown(preview)) == sent


async def test_two_items_linked_to_one_product_send_nothing_unseen(woo):
    """The preview can only name the product as a problem, so neither item's values go."""
    await _fill(woo, [_woo_product(1, "S-1")], [
        ("a", "R-1", {**MINE, **_link("woocommerce", 1)}),
        ("b", "R-2", {**MINE, "sale_price": 8, **_link("woocommerce", 1)})])
    preview = await woo.start()
    assert _sent(woo) <= _shown(preview), {"sent": _sent(woo), "problems": preview["problems"]}


async def test_a_product_the_store_no_longer_lists_is_sent_nothing_unseen(woo):
    """In the store's bin, it still takes what it is sent."""
    woo.binned.append(_woo_product(1, "S-1", status="trash"))
    await _fill(woo, [], [("a", "S-1", {**MINE, **_link("woocommerce", 1)})])
    preview = await woo.start(directions=OUT_ONLY)
    assert _sent(woo) <= _shown(preview), _sent(woo)


async def test_variations_the_store_would_not_list_are_sent_nothing_unseen(woo):
    woo.refused.add(3)
    await _fill(woo, [_woo_product(3, "P-3", **VARIABLE)], [("a", "R-3", {**MINE, **_link("woocommerce", 3, 31)})])
    preview = await woo.start()
    assert _sent(woo) <= _shown(preview), _sent(woo)


# The products a first sync already shows as it sends them, and the ones it leaves alone.
WOO_SHOWN = {
    "matched_by_sku": ([_woo_product(1, "S-1")], [("a", "S-1", MINE)], _of("1", **ALL_MINE)),
    "matched_by_sku_with_an_image": ([_woo_product(1, "S-1")], [("a", "S-1", {**SAME, **_image(1)})],
                                     _of("1", images=1)),
    "linked_and_changed_in_celerp": (
        [_woo_product(1, "S-1")], [("a", "S-1", {**MINE, **_link("woocommerce", 1, agreed=AGREED)})],
        _of("1", **ALL_MINE)),
    "nothing_differs": ([_woo_product(1, "S-1")], [("a", "S-1", {**SAME, **_link("woocommerce", 1, agreed=AGREED)})],
                        set()),
    "no_sku_and_no_item": ([_woo_product(1)], [("a", "R-1", MINE)], set()),
    "no_sku_on_either_side": ([_woo_product(1)], [("a", "", MINE)], set()),
    "one_sku_on_two_items": ([_woo_product(1, "S-1")], [("a", "S-1", MINE), ("b", "s-1 ", MINE)], set()),
}


@pytest.mark.parametrize("history", list(WOO_SHOWN))
async def test_woocommerce_product_is_sent_what_was_shown(woo, history):
    products, items, differs = WOO_SHOWN[history]
    await _fill(woo, products, items)
    preview = await woo.start()
    assert (_sent(woo), _taken(woo, _shown(preview))) == (differs, differs)


def _variant_values(sku: str, **values) -> dict:
    return {"sku": sku, "price": "50.00", "stock": 4, **values}


SHOPIFY = {  # (the product's variants, the item's link, whether the product has this variant only)
    "linked_before": ({1011: _variant_values("")}, _link("shopify", 101, 1011), True),
    "imported_by_an_older_release": ({1011: _variant_values("")}, {"idempotency_key": "shopify:101:1011"}, True),
    "one_of_two_variants": ({1011: _variant_values("", title="Small"), 1012: _variant_values("LS-L", title="Large")},
                            _link("shopify", 101, 1011), False),
}


@pytest.mark.parametrize("match", ["keep", "take"])
@pytest.mark.parametrize("history", list(SHOPIFY))
async def test_shopify_variant_without_a_sku_is_sent_nothing_unseen(shopify, history, match):
    variants, link, only = SHOPIFY[history]
    shopify.products[101] = variants
    await shopify.add("item:a", "R-1", **MINE, is_sync_to_shopify=True, **link)
    preview = await shopify.start(match)
    sent = _sent(shopify)
    assert sent <= _shown(preview), {"sent": sent, "no_sku": preview["no_sku"]}
    differs = _of("101:1011", **(ALL_MINE if only else {"sale_price": 9, "stock": 1}))
    assert sent <= differs
    if match == "keep":
        assert sent in (set(), differs)


@pytest.mark.parametrize("sku, item_sku, fields, differs", [
    ("S-1", "S-1", {"is_sync_to_shopify": True}, ALL_MINE),
    ("S-1", "S-1", {"is_sync_to_shopify": True, **_link("shopify", 101, 1011, agreed=AGREED)}, ALL_MINE),
    ("", "R-1", {"is_sync_to_shopify": True}, {}),
    ("", "", {"is_sync_to_shopify": True}, {}),
    ("", "R-1", {"is_sync_to_shopify": False, **_link("shopify", 101, 1011)}, {}),
], ids=["matched_by_sku", "linked_and_changed_in_celerp", "no_sku_and_no_item", "no_sku_on_either_side", "switched_off"])
async def test_shopify_variant_is_sent_what_was_shown(shopify, sku, item_sku, fields, differs):
    shopify.products[101] = {1011: _variant_values(sku)}
    await shopify.add("item:a", item_sku, **MINE, **fields)
    preview = await shopify.start()
    assert _sent(shopify) == _of("101:1011", **differs) and _sent(shopify) <= _shown(preview)


def _catalogue(rnd: random.Random, platform: str) -> tuple[list, list, set]:
    """Twelve store products, each with its own SKU, none or one of a pair, and Celerp's items
    for most of them: linked before, by an older release, by SKU only or not at all. Returns
    (store records, items, the keys whose shown values are all sent when Celerp's are kept)."""
    records, items, exact = [], [], set()
    for n in range(1, 13):
        variant = 1000 + n if platform == "shopify" else rnd.choice([None, 300 + n])
        key = f"{n}:{variant}" if variant else str(n)
        store_sku = rnd.choice([f"S-{n}", f" s-{n} ", "", "", f"PAIR-{n % 2}"])
        records.append((n, variant, store_sku))
        lead = rnd.choice(["link", "agreed", "older", "sku", "sku", "none"])
        made_up = "WC-" + key.replace(":", "-")
        item_sku = rnd.choice([f"S-{n}", f"S-{n}", made_up, f"MINE-{n}", ""]) if lead != "sku" else store_sku.strip()
        if lead == "none" or (lead == "sku" and store_sku.startswith("PAIR")):
            continue
        fields = {k: rnd.choice([SAME[k], MINE[k]]) for k in SAME}
        if rnd.random() < .2:
            fields["description"] = ""
        if rnd.random() < .3 and not (platform == "woocommerce" and variant):
            fields |= _image(n)
        if platform == "shopify":
            fields["is_sync_to_shopify"] = rnd.random() < .8
        if lead in ("link", "agreed"):
            fields |= _link(platform, n, variant, agreed={**AGREED, "sku": store_sku.strip()}
                            if lead == "agreed" else None)
        elif lead == "older":
            fields |= {"idempotency_key": f"{platform}:{key}",
                       "name": "Ring"}  # by which the store is known as the one it came from
        items.append((f"{n}", item_sku, fields))
        # An older release's link does not say whether the store counts the product's stock, and
        # a product without a SKU is not read in to learn it: its count waits, and is reported.
        uncounted = platform == "woocommerce" and lead == "older" and not store_sku
        if fields.get("is_sync_to_shopify", True) and not store_sku.startswith("PAIR") and not uncounted:
            exact.add(key)
    return records, items, exact


async def _random_catalogue(store, seed: int) -> None:
    platform = store.platform
    records, items, exact = _catalogue(random.Random(seed), platform)
    for n, variant, sku in records:
        if platform == "shopify":
            store.products[n] = {variant: _variant_values(sku)}
            if n % 4 == 0:
                store.products[n] |= {variant + 500: _variant_values(f"OTHER-{n}", title="Other")}
        elif variant:
            store.products.append(_woo_product(n, f"P-{n}", type="variable", variants=[_woo_product(variant, sku)]))
        else:
            store.products.append(_woo_product(n, sku))
    for entity_id, sku, fields in items:
        await store.add(f"item:catalogue-{entity_id}", sku, **fields)
    match = ["keep", "take"][seed % 2]
    preview = await store.start(match)
    sent, shown = _sent(store), _shown(preview)
    assert sent <= shown, {"sent and not shown": sorted(sent - shown, key=str)}
    if match == "keep":
        left = {change for change in _taken(store, shown) - sent if change[0] in exact}
        assert not left, {"shown and not sent": sorted(left, key=str)}


@pytest.mark.parametrize("seed", range(12))
async def test_a_random_woocommerce_catalogue_is_sent_what_was_shown(woo, seed):
    await _random_catalogue(woo, seed)


@pytest.mark.parametrize("seed", range(12))
async def test_a_random_shopify_catalogue_is_sent_what_was_shown(shopify, seed):
    await _random_catalogue(shopify, seed)
