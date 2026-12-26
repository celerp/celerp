# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Pushing a Celerp item's images to a WooCommerce product keeps what the store holds.
WooCommerce takes a product's ``images`` as the whole gallery, so the stand-in store here
replaces the gallery with each list it is sent, as WooCommerce does, and each test checks
the gallery the store holds after."""
from __future__ import annotations

import itertools
import json
import os
os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import httpx
import pytest
import respx
from unittest.mock import AsyncMock

from celerp.connectors.base import ConnectorContext
from celerp.connectors.woocommerce import WooCommerceConnector
from connector_test_support import add_item, connect, connector_session, item_state, seed_company  # noqa: F401

_API = "https://store.example.com/wp-json/wc/v3"
_STORE = "https://store.example.com"
_OUT = {"products": "outbound", "stock": "off", "orders": "off", "customers": "off"}


class Store:
    """One WooCommerce product and the store's media library. ``gallery`` lists the
    product's image ids in order; ``library`` holds every image by id with its name.
    ``reorder`` answers a gallery change with the images in another order than sent;
    ``lose_reply`` applies the next gallery change and answers 502."""

    def __init__(self, product_id: str, gallery: list[tuple[int, str]]):
        self.product_id = int(product_id)
        self.library = {image_id: name for image_id, name in gallery}
        self.gallery = [image_id for image_id, _ in gallery]
        self.ids = itertools.count(900)
        self.reorder = False
        self.lose_reply = False
        self.created: list[str] = []
        self.puts = 0

    def _images(self, ids: list[int]) -> list[dict]:
        return [{"id": i, "src": f"https://store.example.com/wp-content/uploads/{i}.jpg",
                 "name": self.library[i], "alt": ""} for i in ids]

    def get(self, request):
        return httpx.Response(200, json={"id": self.product_id, "images": self._images(self.gallery)})

    def put(self, request):
        body = json.loads(request.content)
        self.puts += 1
        if "images" not in body:
            return httpx.Response(200, json={"id": self.product_id, "images": self._images(self.gallery)})
        gallery = []
        for image in body["images"]:
            if "id" in image:
                if image["id"] not in self.library:
                    return httpx.Response(400, json={"code": "woocommerce_product_invalid_image_id",
                                                     "message": f"#{image['id']} is an invalid image ID."})
                gallery.append(image["id"])
                continue
            image_id = next(self.ids)
            name = image.get("name") or image["src"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
            self.library[image_id] = name
            self.created.append(name)
            gallery.append(image_id)
        self.gallery = gallery
        if self.lose_reply:
            self.lose_reply = False
            return httpx.Response(502, text="Bad Gateway")
        shown = list(reversed(gallery)) if self.reorder else gallery
        return httpx.Response(200, json={"id": self.product_id, "images": self._images(shown)})


def _image(fid: str, *, hero=False, filename=None, pulled: int | None = None) -> dict:
    f = {"id": fid, "filename": filename or f"{fid}.jpg", "mime": "image/jpeg", "is_hero": hero,
         "document_tag": "product_images", "url": f"/static/attachments/c/{fid}.jpg"}
    if pulled:
        f["remote"] = {"woocommerce": {"id": str(pulled), "src": f"https://cdn.example.com/{pulled}.jpg",
                                       "store": _STORE}}
    return f


async def _company(session, name: str, product_id: str, files: list, *, link: dict | None = None):
    """A company connected to the store with one item linked to ``product_id`` whose
    fields the store already agrees on, so only images are in question."""
    from celerp.services.field_fingerprints import fingerprint

    values = {"sku": "W-1", "name": "Jug", "description": "Clay", "sale_price": 12.0}
    cid = await seed_company(session, name)
    external = {"product_id": product_id, "sync_enabled": True, "remote_deleted": False,
                "field_fingerprints": {k: fingerprint(v) for k, v in values.items()}, **(link or {})}
    await add_item(session, cid, "item:j", values.pop("sku"), external_links={"woocommerce": external},
                   files=files, **values)
    await connect(session, cid, "woocommerce", _OUT)
    return cid, ConnectorContext(company_id=str(cid), access_token="ck:cs", store_handle=_STORE)


@pytest.fixture
def shared(monkeypatch):
    """New images reach the store by a short-lived link of their own."""
    monkeypatch.setattr("celerp.services.relay_share.mint_media_url",
                        AsyncMock(side_effect=lambda company_id, file: f"https://share.example.com/m/{file['id']}.jpg"))
    monkeypatch.setattr("celerp.services.attachments.company_file_size", AsyncMock(return_value=1024))


async def _push(ctx, store: Store):
    with respx.mock:
        respx.get(f"{_API}/products/{store.product_id}").mock(side_effect=store.get)
        respx.put(f"{_API}/products/{store.product_id}").mock(side_effect=store.put)
        return await WooCommerceConnector().sync_products_out(ctx)


async def _link(session, cid) -> dict:
    from celerp.connectors.product_links import external_link_for_state
    return external_link_for_state(await item_state(session, cid, "item:j"), "woocommerce")


_MERCHANT = [(21, "front"), (22, "side"), (23, "lifestyle")]


def _named(store: Store, fid: str) -> int:
    [image_id] = [i for i, name in store.library.items() if name == f"celerp-image-{fid}"]
    return image_id


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_a_new_image_joins_the_gallery_beside_the_stores_own(connector_session):
    """An item holding one image pulled from the store and one added in Celerp: the new
    image joins the gallery and the store's images Celerp never pulled stay in it."""
    session = connector_session
    store = Store("701", _MERCHANT)
    cid, ctx = await _company(session, "WooKeeps", "701", [_image("f21", hero=True, pulled=21), _image("fnew")])

    result = await _push(ctx, store)

    assert not result.errors and not result.attention, (result.errors, result.attention)
    new = _named(store, "fnew")
    assert set(store.gallery) == {21, 22, 23, new} and store.gallery[0] == 21
    assert (await _link(session, cid))["media_ids"] == {"fnew": str(new)}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_a_second_push_with_nothing_changed_sends_nothing(connector_session):
    session = connector_session
    store = Store("702", _MERCHANT)
    _, ctx = await _company(session, "WooTwice", "702", [_image("f21", hero=True, pulled=21), _image("fnew")])

    await _push(ctx, store)
    gallery, puts = list(store.gallery), store.puts
    result = await _push(ctx, store)

    assert {21, 22, 23} <= set(gallery)
    assert store.puts == puts and store.gallery == gallery and store.created == ["celerp-image-fnew"]
    assert result.skipped == 1 and not result.attention


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_ids_are_matched_by_image_not_by_place_in_the_reply(connector_session):
    """The store answers with the gallery in its own order: each Celerp image is recorded
    against the image the store made from it."""
    session = connector_session
    store = Store("703", _MERCHANT)
    store.reorder = True
    cid, ctx = await _company(session, "WooOrder", "703", [_image("fa", hero=True), _image("fb")])

    result = await _push(ctx, store)

    assert not result.attention
    assert (await _link(session, cid))["media_ids"] == {"fa": str(_named(store, "fa")),
                                                        "fb": str(_named(store, "fb"))}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_images_sharing_a_filename_each_reach_the_store(connector_session):
    session = connector_session
    store = Store("704", [])
    cid, ctx = await _company(session, "WooSameName", "704", [
        _image("fp", hero=True, filename="photo.jpg"), _image("fq", filename="photo.jpg")])

    await _push(ctx, store)

    fp, fq = _named(store, "fp"), _named(store, "fq")
    assert fp != fq and store.gallery == [fp, fq]
    assert (await _link(session, cid))["media_ids"] == {"fp": str(fp), "fq": str(fq)}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_whose_reply_was_lost_is_found_not_sent_again(connector_session):
    """The store took the gallery but its reply never came: no one is asked to act on a
    gateway error, and the next run finds the image the store made instead of sending it
    again."""
    session = connector_session
    store = Store("705", _MERCHANT)
    store.lose_reply = True
    cid, ctx = await _company(session, "WooLost", "705", [_image("f21", hero=True, pulled=21), _image("fnew")])

    first = await _push(ctx, store)
    second = await _push(ctx, store)

    assert not first.attention and not second.attention and not second.errors
    assert store.created == ["celerp-image-fnew"]
    new = _named(store, "fnew")
    assert set(store.gallery) == {21, 22, 23, new}
    assert (await _link(session, cid))["media_ids"] == {"fnew": str(new)}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_removed_in_celerp_leaves_the_gallery_and_only_it(connector_session):
    """An image Celerp sent, then removed from the item by a person, leaves the gallery;
    the store's own images stay."""
    session = connector_session
    store = Store("706", [*_MERCHANT, (30, "celerp-image-fsent")])
    cid, ctx = await _company(session, "WooRemoved", "706", [_image("f21", hero=True, pulled=21)],
                              link={"media_ids": {"fsent": "30"}})

    result = await _push(ctx, store)

    assert not result.errors and not result.attention
    assert set(store.gallery) == {21, 22, 23}
    assert not (await _link(session, cid)).get("media_ids")


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_item_whose_last_sent_image_was_removed_takes_only_that_off(connector_session):
    """A person removed every image from the item: the one Celerp sent leaves the
    gallery and the store's own images stay."""
    session = connector_session
    store = Store("707", [*_MERCHANT, (31, "celerp-image-fgone")])
    cid, ctx = await _company(session, "WooEmptied", "707", [], link={"media_ids": {"fgone": "31"}})

    result = await _push(ctx, store)

    assert not result.errors and not result.attention
    assert store.gallery == [21, 22, 23]
    assert not (await _link(session, cid)).get("media_ids")
