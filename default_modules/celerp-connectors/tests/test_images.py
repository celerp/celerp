# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Tests for connector image/file helpers (celerp/connectors/images.py)."""
from __future__ import annotations

import os
os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx

from celerp.connectors.images import (
    _already_held,
    _is_image_mime,
    download_and_emit_file,
    pull_store_files,
)


# ── pure helpers ─────────────────────────────────────────────────────────────

_CDN = "https://cdn.shopify.com/s/files/1/0001/products/front.jpg"
# What an earlier desktop holds after pulling the image: the store's older image id
# (synthetic) beside the same address the store serves now.
_HELD = [{"id": "file-1", "mime": "image/jpeg", "remote": {"shopify": {"id": "1001", "src": _CDN, "store": "demo"}}}]


def test_an_image_already_held_matches_by_its_address_when_the_store_now_names_it_otherwise():
    """A store that names an image by a different id than the one an earlier pull
    stored still serves it at the same address: the item already holds it, so it is
    not pulled a second time. A different address with a different id is a new image,
    and the same address from another store is that store's own."""
    from celerp.connectors.shopify import ShopifyConnector, _product_record
    node = {"id": "gid://shopify/Product/77", "legacyResourceId": "77", "title": "Mug", "updatedAt": None,
            "media": {"nodes": [{"id": "gid://shopify/MediaImage/5001", "image": {"url": _CDN, "altText": None}}],
                      "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "variants": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}
    [pulled] = ShopifyConnector._product_files(_product_record(node))
    remote = {"id": str(pulled["remote_id"]), "src": pulled["url"], "store": "demo"}
    assert remote["id"] == "5001"
    assert _already_held(_HELD, "shopify", remote, {})
    assert not _already_held(_HELD, "shopify", {"id": "5002", "src": _CDN + "?other", "store": "demo"}, {})
    assert not _already_held(_HELD, "shopify", {**remote, "store": "another"}, {})
    assert _already_held(_HELD, "shopify", {"id": "1001", "src": _CDN + "?v=2", "store": "demo"}, {})

def test_is_image_mime():
    assert _is_image_mime("image/png")
    assert not _is_image_mime("application/pdf")


# ── download_and_emit_file ───────────────────────────────────────────────────

def _proj(files):
    p = MagicMock()
    p.state = {"files": files}
    return p


def _sess(projection):
    s = MagicMock()
    s.get = AsyncMock(return_value=projection)
    return s


_ARGS = ("co", "item:1", "https://x.test/img.jpg", "f.jpg", "product_images", True)
_FROM = {"platform": "woocommerce", "store": "https://x.test", "remote_id": 5}


@pytest.fixture(autouse=True)
def _public_url_validation():
    with patch(
        "celerp.services.outbound_url.validate_public_base_url",
        new=AsyncMock(side_effect=lambda url, **_: url),
    ):
        yield


@pytest.mark.asyncio
async def test_download_emit_no_projection_is_present():
    assert await download_and_emit_file(_sess(None), *_ARGS, **_FROM) == "present"


@pytest.mark.asyncio
async def test_download_emit_already_stored_is_present():
    sess = _sess(_proj([{"url": "/static/x.jpg", "remote": {"woocommerce": {
        "id": "5", "src": "https://x.test/old.jpg", "store": "https://x.test"}}}]))
    assert await download_and_emit_file(sess, *_ARGS, **_FROM) == "present"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,store", [("shopify", "demo.myshopify.com"), ("woocommerce", "https://x.test")])
async def test_pushed_image_is_not_pulled_back(platform, store):
    """An image added in Celerp and sent to the store is held there under the id the store
    gave it, which the item's link records: a product pull meeting that id attaches no copy.
    An image the store added of its own is still pulled."""
    projection = _proj([{"id": "f9", "url": "/static/f9.png", "mime": "image/png"}])
    projection.state["external_links"] = {platform: {"product_id": "605", "media_ids": {"f9": "777"}}}
    args = ("co", "item:1", "https://x.test/copy.jpg", "copy.jpg", "product_images", False)
    with respx.mock:
        fetched = respx.get("https://x.test/copy.jpg").mock(return_value=httpx.Response(404))
        assert await download_and_emit_file(_sess(projection), *args, platform=platform, store=store,
                                            remote_id=777) == "present"
        assert not fetched.called
        assert await download_and_emit_file(_sess(projection), *args, platform=platform, store=store,
                                            remote_id=778) == "failed"
        assert fetched.called


@pytest.mark.asyncio
async def test_download_emit_download_failure_is_failed():
    sess = _sess(_proj([]))
    with respx.mock:
        respx.get("https://x.test/img.jpg").mock(return_value=httpx.Response(500))
        assert await download_and_emit_file(sess, *_ARGS, **_FROM) == "failed"


@pytest.mark.asyncio
async def test_download_emit_store_failure_is_failed():
    sess = _sess(_proj([]))
    with respx.mock, \
         patch("celerp.services.attachments.store_upload", new=AsyncMock(side_effect=RuntimeError("disk full"))):
        respx.get("https://x.test/img.jpg").mock(
            return_value=httpx.Response(200, content=b"abc", headers={"content-type": "image/jpeg"}))
        assert await download_and_emit_file(sess, *_ARGS, **_FROM) == "failed"


@pytest.mark.asyncio
async def test_download_emit_success_emits_event():
    sess = _sess(_proj([]))
    meta = {"id": "f1", "filename": "f.jpg", "mime": "image/jpeg", "size": 3, "url": "/files/f1"}
    emit = AsyncMock()
    with respx.mock, \
         patch("celerp.services.attachments.store_upload", new=AsyncMock(return_value=meta)), \
         patch("celerp.services.attachments.emit_event", new=emit):
        respx.get("https://x.test/img.jpg").mock(
            return_value=httpx.Response(200, content=b"abc", headers={"content-type": "image/jpeg"}))
        result = await download_and_emit_file(sess, *_ARGS, **_FROM)
    assert result == "attached"
    emit.assert_awaited_once()
    kwargs = emit.await_args.kwargs
    assert kwargs["event_type"] == "item.file.attached"
    assert kwargs["data"]["file_id"] == "f1"
    assert kwargs["data"]["is_hero"] is True
    assert kwargs["data"]["remote"] == {"woocommerce": {
        "id": "5", "src": "https://x.test/img.jpg", "store": "https://x.test"}}
    assert kwargs["actor_id"] is None


@pytest.mark.asyncio
async def test_download_emit_guesses_mime_when_header_missing():
    """No content-type header → fall back to mimetypes.guess_type from filename."""
    sess = _sess(_proj([]))
    meta = {"id": "f2", "filename": "f.jpg", "mime": "image/jpeg", "size": 3, "url": "/x"}
    captured = {}

    async def _store(company_id, upload):
        captured["ct"] = upload.headers.get("content-type")
        return meta

    with respx.mock, \
         patch("celerp.services.attachments.store_upload", new=_store), \
         patch("celerp.services.attachments.emit_event", new=AsyncMock()):
        respx.get("https://x.test/img.jpg").mock(return_value=httpx.Response(200, content=b"abc"))  # no content-type
        result = await download_and_emit_file(sess, *_ARGS, **_FROM)
    assert result == "attached"
    assert captured["ct"] == "image/jpeg"  # guessed from f.jpg


# ── inbound pulls dedupe by the store's image id ─────────────────────────────

from connector_test_support import (  # noqa: E402,F401
    add_item, connector_session, item_state, seed_company, shopify_from_rest,
)


@pytest.mark.asyncio
async def test_inbound_image_pull_is_idempotent(connector_session):
    import itertools

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.woocommerce import WooCommerceConnector

    session = connector_session
    cid = await seed_company(session, "ImagePull")
    await add_item(session, cid, "item:img", "IMG-1", external_links={"woocommerce": {"product_id": "1"}})
    ctx = ConnectorContext(company_id=str(cid), access_token="k:s", store_handle="https://store.example.com")
    product = {"images": [
        {"id": 11, "src": "https://cdn.example.com/a.jpg", "name": "a"},
        {"id": 12, "src": "https://cdn.example.com/b.jpg", "name": "b"},
    ], "meta_data": []}
    ids = itertools.count(1)

    async def store(company_id, upload):
        n = next(ids)
        return {"id": f"f{n}", "filename": upload.filename, "mime": "image/jpeg", "size": 3,
                "url": f"/static/attachments/{company_id}/f{n}.jpg"}

    with respx.mock, patch("celerp.services.attachments.store_upload", new=store):
        respx.get(url__regex=r"https://cdn\.example\.com/.*").mock(
            return_value=httpx.Response(200, content=b"abc", headers={"content-type": "image/jpeg"}))
        for _ in range(2):
            await pull_store_files(ctx, WooCommerceConnector(), key="1", label="a", entity_id="item:img",
                                   files=WooCommerceConnector._product_files(product), pending={},
                                   processed=set(), operation=None)

    files = (await item_state(session, cid, "item:img"))["files"]
    assert len(files) == 2
    assert [f["remote"]["woocommerce"]["id"] for f in files] == ["11", "12"]


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.asyncio
async def test_outbound_never_sends_relative_image_src(connector_session, monkeypatch):
    """A Celerp image goes to the store through a short-lived public link; once the
    store returns its own id for it, later pushes send that id. Without a link nothing
    relative is ever sent: the image waits on a person."""
    import json

    monkeypatch.setattr("celerp.services.attachments.company_file_size", AsyncMock(return_value=1024))

    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.woocommerce import WooCommerceConnector
    from celerp.services.field_fingerprints import fingerprint
    from celerp.connectors.product_links import external_link_for_state
    from connector_test_support import connect

    session = connector_session
    cid = await seed_company(session, "MintedImage")
    files = [{"id": "f9", "filename": "hero.png", "mime": "image/png", "is_hero": True,
              "document_tag": "product_images", "url": f"/static/attachments/{cid}/f9.png"}]
    values = {"sku": "M-1", "name": "Mint", "description": "", "sale_price": 1.0}
    await add_item(session, cid, "item:m", "M-1", name="Mint", description="", sale_price=1.0, files=files,
                   external_links={"woocommerce": {
                       "product_id": "605", "sync_enabled": True, "remote_deleted": False,
                       "field_fingerprints": {k: fingerprint(v) for k, v in values.items()}}})
    await connect(session, cid, "woocommerce", {"products": "outbound", "stock": "off", "orders": "off",
                                                "customers": "off"})
    ctx = ConnectorContext(company_id=str(cid), access_token="ck:cs", store_handle="https://store.example.com")

    with respx.mock:
        respx.get("https://store.example.com/wp-json/wc/v3/products/605").mock(
            return_value=httpx.Response(200, json={"id": 605, "images": []}))
        put = respx.put("https://store.example.com/wp-json/wc/v3/products/605").mock(
            return_value=httpx.Response(200, json={"id": 605, "images": [{"id": 777, "name": "celerp-image-f9"}]}))
        with patch("celerp.services.relay_share.mint_media_url", new=AsyncMock(return_value=None)):
            unshared = await WooCommerceConnector().sync_products_out(ctx)
        assert not put.called
        assert [e["kind"] for e in unshared.attention] == ["image"]

        with patch("celerp.services.relay_share.mint_media_url",
                   new=AsyncMock(return_value="https://share.example.com/m/tok/f9.png")):
            await WooCommerceConnector().sync_products_out(ctx)
        sent = json.loads(put.calls.last.request.content)
        assert sent == {"images": [{"src": "https://share.example.com/m/tok/f9.png", "name": "celerp-image-f9"}]}
        link = external_link_for_state(await item_state(session, cid, "item:m"), "woocommerce")
        assert link["media_ids"] == {"f9": "777"}
    for call in put.calls:
        for image in json.loads(call.request.content).get("images", []):
            assert not str(image.get("src", "")).startswith("/")


# ── short-lived image links for a store to fetch ──────────────────────────────

@pytest.mark.asyncio
async def test_mint_media_url_asks_the_relay_with_the_image_name(media_tokens_in_test_transaction):
    from celerp.services.relay_share import mint_media_url

    image = {"id": "f1", "mime": "image/jpeg", "url": "/static/attachments/c1/f1.jpg"}
    with patch("celerp.gateway.state.relay_http_url", return_value="https://relay.test"), \
            patch("celerp.gateway.state.relay_session_headers", return_value={"X-Session-Token": "s"}), \
            respx.mock:
        mint = respx.post("https://relay.test/media/mint").mock(
            return_value=httpx.Response(200, json={"url": "https://share.example.com/m/e/f1.jpg"}))
        assert await mint_media_url("c1", image) == "https://share.example.com/m/e/f1.jpg"
        sent = __import__("json").loads(mint.calls[0].request.content)
        assert sent["filename"] == "f1.jpg"
        # The relay wraps only its own token shape.
        assert __import__("re").fullmatch(r"[A-Za-z0-9_-]{43}", sent["media_token"])
        mint.mock(return_value=httpx.Response(402))
        assert await mint_media_url("c1", image) is None
    assert await mint_media_url("c1", {"id": "d", "mime": "application/pdf", "url": "/x.pdf"}) is None


@pytest.mark.asyncio
async def test_an_image_above_the_relays_limit_is_never_linked_and_says_why(media_tokens_in_test_transaction):
    """The relay advertises the largest image a store can fetch (hello_ack tunnel limits);
    a larger one gets no link, and the reason names its size and the limit."""
    import uuid

    from celerp.config import settings
    from celerp.connectors.base import ConnectorContext
    from celerp.connectors.images import store_images
    from celerp.gateway import state

    cid = str(uuid.uuid4())
    folder = settings.data_dir / "static" / "attachments" / cid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "big.png").write_bytes(b"x" * 3 * 1024 * 1024)
    (folder / "small.png").write_bytes(b"x" * 1024)
    files = [{"id": "big", "mime": "image/png", "is_hero": True, "url": f"/static/attachments/{cid}/big.png"},
             {"id": "small", "mime": "image/png", "document_tag": "product_images",
              "url": f"/static/attachments/{cid}/small.png"}]
    ctx = ConnectorContext(company_id=cid, access_token="t", store_handle="https://store.example.com")
    mint = AsyncMock(return_value="https://share.example.com/m/e/x.png")
    with patch.object(state, "_tunnel_limits", {"media_max_bytes": 2 * 1024 * 1024}), \
            patch("celerp.services.relay_share.mint_media_url", new=mint):
        images, reason = await store_images(ctx, "woocommerce", "WooCommerce", files, {})
    assert images == [] and not mint.called
    assert "big" in reason and "3" in reason and "2" in reason and "WooCommerce" in reason


# ── a file that could not be pulled waits on a person and is pulled at a later sync ──

_PICTURED = {"woocommerce": ("https://store.example.com", "https://store.example.com/wp-json/wc/v3/products"),
             "shopify": ("pictured.myshopify.com",
                         "https://pictured.myshopify.com/admin/api/2026-10/graphql.json")}


# item:img linked to the store's product 7, as an earlier import left it.
_LINKS = {"woocommerce": {"product_id": "7"}, "shopify": {"product_id": "7", "variant_id": "70"}}


def _store_products(platform: str, images: list[dict] | None):
    """One store product with ``images`` (id, src, name), as the store answers it; with
    ``images`` None the store lists no product."""
    if images is None:
        return (httpx.Response(200, json=[], headers={"X-WP-TotalPages": "1"}) if platform == "woocommerce"
                else httpx.Response(200, json={"products": []}))
    if platform == "woocommerce":
        return httpx.Response(200, json=[{"id": 7, "sku": "IMG-1", "name": "Pictured", "regular_price": "5.00",
                                          "images": images}], headers={"X-WP-TotalPages": "1"})
    return httpx.Response(200, json={"products": [{
        "id": 7, "title": "Pictured", "variants": [{"id": 70, "sku": "IMG-1", "title": "Default Title", "price": "5"}],
        "images": [{"id": i["id"], "src": i["src"], "alt": i["name"], "position": n}
                   for n, i in enumerate(images, 1)]}]})


async def _sync(platform: str, cid, *, images: list[dict] | None, broken=(), store_fails=False, attention=None):
    """One product pull of ``platform``'s store onto item:img (no product with ``images`` None):
    the images whose address is in ``broken`` fail to download, and every store of a file
    fails with ``store_fails``."""
    import itertools

    from celerp.connectors import get
    from celerp.connectors.base import ConnectorContext

    connector = get(platform)
    handle, products_url = _PICTURED[platform]
    ctx = ConnectorContext(company_id=str(cid), access_token="k:s", store_handle=handle)
    ids = itertools.count(1)

    async def store(company_id, upload):
        if store_fails:
            raise OSError("disk full")
        n = next(ids)
        return {"id": f"{platform}-{upload.filename}-{n}", "filename": upload.filename, "mime": "image/jpeg",
                "size": 3, "url": f"/static/attachments/{company_id}/{platform}-{n}.jpg"}

    def cdn(request):
        if str(request.url) in broken:
            return httpx.Response(503)
        return httpx.Response(200, content=b"abc", headers={"content-type": "image/jpeg"})

    with respx.mock, patch("celerp.services.attachments.store_upload", new=store), patch(
        "celerp_inventory.services.upsert_external_product", new=AsyncMock(return_value=("updated", "item:img")),
    ), patch.object(type(connector), "_reconcile_missing_product_links", new=AsyncMock(return_value=0), create=True):
        if platform == "shopify":
            respx.post(products_url).mock(side_effect=shopify_from_rest(_store_products(platform, images)))
        else:
            respx.get(products_url).mock(return_value=_store_products(platform, images))
        respx.get(url__regex=r"https://cdn\.example\.com/.*").mock(side_effect=cdn)
        return await connector.sync_products(ctx, attention=attention)


def _unpulled(result) -> list[dict]:
    return [e for e in result.attention or [] if e.get("kind") == "files"]


_A = {"id": 11, "src": "https://cdn.example.com/a.jpg", "name": "a"}
_B = {"id": 12, "src": "https://cdn.example.com/b.jpg", "name": "b"}


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.parametrize("platform", ["woocommerce", "shopify"])
@pytest.mark.asyncio
async def test_an_image_that_fails_to_download_waits_on_a_person_and_the_others_are_attached(
        connector_session, platform):
    cid = await seed_company(connector_session, f"Partial{platform}")
    await add_item(connector_session, cid, "item:img", "IMG-1", external_links={platform: _LINKS[platform]})

    result = await _sync(platform, cid, images=[_A, _B], broken={_B["src"]})

    files = (await item_state(connector_session, cid, "item:img"))["files"]
    assert [f["remote"][platform]["id"] for f in files] == ["11"]
    [entry] = _unpulled(result)
    assert (entry["label"], entry["entity_id"], [f["url"] for f in entry["files"]]) == (
        "Pictured", "item:img", [_B["src"]])
    assert entry["reason"] and "connectors." not in entry["reason"]


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.asyncio
async def test_images_that_cannot_be_stored_wait_on_a_person(connector_session):
    cid = await seed_company(connector_session, "StoreDown")
    await add_item(connector_session, cid, "item:img", "IMG-1", external_links={"woocommerce": _LINKS["woocommerce"]})

    result = await _sync("woocommerce", cid, images=[_A, _B], store_fails=True)

    assert not (await item_state(connector_session, cid, "item:img")).get("files")
    [entry] = _unpulled(result)
    assert [f["url"] for f in entry["files"]] == [_A["src"], _B["src"]]


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.parametrize("platform", ["woocommerce", "shopify"])
@pytest.mark.asyncio
async def test_an_image_that_failed_is_pulled_once_when_the_store_serves_it_again(connector_session, platform):
    """The next sync pulls the waiting image although the store no longer lists its product,
    and later syncs, with or without the product, attach nothing twice."""
    cid = await seed_company(connector_session, f"Retry{platform}")
    await add_item(connector_session, cid, "item:img", "IMG-1", external_links={platform: _LINKS[platform]})

    first = await _sync(platform, cid, images=[_A, _B], broken={_B["src"]})
    assert _unpulled(first)
    retried = await _sync(platform, cid, images=None, attention=first.attention)
    assert not _unpulled(retried)
    files = (await item_state(connector_session, cid, "item:img"))["files"]
    assert sorted(f["remote"][platform]["id"] for f in files) == ["11", "12"]

    unread = await _sync(platform, cid, images=None, attention=retried.attention)
    again = await _sync(platform, cid, images=[_A, _B], attention=unread.attention)
    assert not _unpulled(unread) and not _unpulled(again)
    files = (await item_state(connector_session, cid, "item:img"))["files"]
    assert sorted(f["remote"][platform]["id"] for f in files) == ["11", "12"]


@pytest.mark.usefixtures("inside_execution")
@pytest.mark.parametrize("change", ["stopped", "detached", "other_platform"])
@pytest.mark.asyncio
async def test_a_waiting_image_is_dropped_once_its_link_no_longer_takes_store_changes(connector_session, change):
    """The image that failed waits; the person then stops the link, or it is detached, or
    the item is linked to another platform's product instead. The next sync pulls nothing,
    as a products sync would not, and the image no longer waits."""
    from celerp_inventory.services import detach_external_link, set_external_link, set_external_link_state

    cid = await seed_company(connector_session, f"Dropped{change}")
    await add_item(connector_session, cid, "item:img", "IMG-1", external_links={"woocommerce": _LINKS["woocommerce"]})
    first = await _sync("woocommerce", cid, images=[_A, _B], broken={_B["src"]})
    assert _unpulled(first)
    if change == "stopped":
        await set_external_link_state(connector_session, cid, "item:img", "woocommerce", sync_enabled=False)
    else:
        await detach_external_link(connector_session, cid, "item:img", "woocommerce")
        if change == "other_platform":
            await set_external_link(connector_session, cid, "item:img", "shopify", _LINKS["shopify"])
    await connector_session.commit()

    retried = await _sync("woocommerce", cid, images=None, attention=first.attention)
    files = (await item_state(connector_session, cid, "item:img")).get("files") or []
    assert [f["remote"]["woocommerce"]["id"] for f in files if "woocommerce" in (f.get("remote") or {})] == ["11"]
    assert not _unpulled(retried)
