# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Pushing Celerp items to Shopify products keeps what the store holds: the store's other
media, the common product title of a product with several variants, and an image sent
once. Run against a stand-in store that answers the Admin GraphQL operations as Shopify
does and keeps the product's media, so each test checks what the store holds after."""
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
from celerp.connectors.shopify import ShopifyConnector
from connector_test_support import add_item, connect, connector_session, item_state, seed_company  # noqa: F401

_GRAPHQL = "https://test-store.myshopify.com/admin/api/2026-10/graphql.json"
_STORE = "test-store.myshopify.com"
_OUT = {"products": "outbound", "stock": "off", "orders": "off", "customers": "off"}


class Stopped(BaseException):
    """Celerp stops in the middle of a push, so nothing after this point runs."""


class Store:
    """One Shopify product, its media and the store's files. ``media`` lists the product's
    media gids in the store's order; ``files`` holds every file by gid with its filename,
    status and the products that use it. ``ready_after`` is the status read at which a new
    file is READY (0: ready at once, 1: at the first look after its creation); ``fail`` names filenames whose
    processing fails; ``lose_create`` drops the reply of the next file creation after the
    store made the file; ``refuse_price`` refuses the next price; ``stop_at`` is an (operation,
    how many times it was sent) at which Celerp stops before the store takes it."""

    def __init__(self, product_id: str, *, title: str, single: bool, media: list[tuple[str, str]]):
        self.product = f"gid://shopify/Product/{product_id}"
        self.title, self.single = title, single
        self.description = None
        self.prices: dict[str, str] = {}
        self.files: dict[str, dict] = {}
        self.media: list[str] = []
        self.ids = itertools.count(9000)
        self.ready_after = 0
        self.fail: set[str] = set()
        self.lose_create = False
        self.refuse_price = False
        self.stop_at: tuple[str, int] | None = None
        self.sent: list[str] = []
        for gid, kind in media:
            self.files[gid] = {"filename": gid.rsplit("/", 1)[-1], "status": "READY", "kind": kind,
                               "reads": 0, "products": {self.product}}
            self.media.append(gid)

    def _status(self, gid: str) -> str:
        f = self.files[gid]
        if f["filename"] in self.fail:
            return "FAILED"
        f["reads"] += 1
        return "READY" if f["reads"] >= self.ready_after else "PROCESSING"

    @staticmethod
    def _errors(status: str) -> list[dict]:
        return [{"message": "Image could not be processed"}] if status == "FAILED" else []

    def reply(self, request):
        body = json.loads(request.content)
        query, v = body["query"], body.get("variables") or {}
        op = next(name for name in ("productSet", "productUpdate", "productVariantsBulkUpdate", "fileCreate",
                                    "fileUpdate", "files(", "hasOnlyDefaultVariant", "node(")
                  if name in query)
        self.sent.append(op)
        if self.stop_at == (op, self.sent.count(op)):
            raise Stopped
        if op == "productSet":  # replaces the product's whole media list: never wanted
            self.media = [f["id"] for f in v["input"].get("files", []) if "id" in f]
            return httpx.Response(200, json={"data": {"productSet": {"product": {
                "id": self.product, "media": {"nodes": [{"id": m} for m in self.media]}}, "userErrors": []}}})
        if op == "hasOnlyDefaultVariant":
            return httpx.Response(200, json={"data": {"product": {"hasOnlyDefaultVariant": self.single}}})
        if op == "productUpdate":
            assert "media" not in v, "media goes through files, one at a time"
            p = v["product"]
            self.title = p.get("title", self.title)
            self.description = p.get("descriptionHtml", self.description)
            return httpx.Response(200, json={"data": {"productUpdate": {
                "product": {"id": self.product}, "userErrors": []}}})
        if op == "productVariantsBulkUpdate" and self.refuse_price:
            self.refuse_price = False
            return httpx.Response(200, json={"data": {"productVariantsBulkUpdate": {
                "userErrors": [{"message": "Price is not allowed"}]}}})
        if op == "productVariantsBulkUpdate":
            for variant in v["variants"]:
                self.prices[variant["id"]] = variant["price"]
            return httpx.Response(200, json={"data": {"productVariantsBulkUpdate": {"userErrors": []}}})
        if op == "fileCreate":
            [f] = v["input"]  # one image per creation, so the reply names it
            gid = f"gid://shopify/MediaImage/{next(self.ids)}"
            self.files[gid] = {"filename": f["filename"], "status": "UPLOADED", "kind": "IMAGE",
                               "reads": 0, "products": set(), "source": f["originalSource"]}
            if self.lose_create:
                self.lose_create = False
                return httpx.Response(502)
            status = self._status(gid) if self.ready_after == 0 else "UPLOADED"
            return httpx.Response(200, json={"data": {"fileCreate": {
                "made": [{"id": gid, "fileStatus": status, "fileErrors": self._errors(status)}], "userErrors": []}}})
        if op == "files(":
            stem = v["query"].split("filename:", 1)[1].strip("'\"*")
            nodes = [{"id": gid, "fileStatus": (status := self._status(gid)), "fileErrors": self._errors(status)}
                     for gid, f in self.files.items() if f["filename"].startswith(stem)]
            return httpx.Response(200, json={"data": {"found": {"nodes": nodes}}})
        if op == "node(":
            gid = v["id"]
            status = self._status(gid)
            return httpx.Response(200, json={"data": {"node": {"id": gid, "fileStatus": status,
                                                               "fileErrors": self._errors(status)}}})
        if op == "fileUpdate":
            errors = []
            for i, f in enumerate(v["input"]):
                gid = f["id"]
                if gid not in self.files:
                    errors.append({"field": ["files", str(i), "id"], "message": "File does not exist",
                                   "code": "FILE_DOES_NOT_EXIST"})
                    continue
                if self.files[gid]["status"] != "READY" and self._status(gid) != "READY":
                    errors.append({"field": ["files", str(i)], "message": "Non-ready files can't be updated",
                                   "code": "NON_READY_STATE"})
                    continue
                self.files[gid]["status"] = "READY"
                for product in f.get("referencesToAdd") or []:
                    self.files[gid]["products"].add(product)
                    if gid not in self.media:
                        self.media.append(gid)
                for product in f.get("referencesToRemove") or []:
                    self.files[gid]["products"].discard(product)
                    if gid in self.media:
                        self.media.remove(gid)
            return httpx.Response(200, json={"data": {"fileUpdate": {"userErrors": errors}}})
        return httpx.Response(400, json={"errors": [{"message": "unexpected query"}]})


def _image(fid: str, *, hero=False, filename=None, pulled: str | None = None) -> dict:
    f = {"id": fid, "filename": filename or f"{fid}.jpg", "mime": "image/jpeg", "is_hero": hero,
         "document_tag": "product_images", "url": f"/static/attachments/c/{fid}.jpg"}
    if pulled:
        f["remote"] = {"shopify": {"id": pulled, "src": f"https://cdn.example.com/{pulled}.jpg", "store": _STORE}}
    return f


async def _company(session, name: str, items: list[dict]):
    """A company connected to the store with ``items`` linked to their Shopify variants and
    their store sync turned on."""
    from celerp.connectors.ownership import lock_connector_key
    from celerp.events.engine import emit_event
    from celerp.services.field_fingerprints import fingerprint

    cid = await seed_company(session, name)
    for item in items:
        item = dict(item)
        entity_id, product_id, variant_id = item.pop("entity_id"), item.pop("product_id"), item.pop("variant_id")
        agreed = item.pop("agreed", None)
        link = {"product_id": product_id, "variant_id": variant_id, "sync_enabled": True,
                "remote_deleted": False, **item.pop("link", {})}
        if agreed is not None:
            link["field_fingerprints"] = {k: fingerprint(v) for k, v in agreed.items()}
        await add_item(session, cid, entity_id, item.pop("sku"), external_links={"shopify": link}, **item)
        await lock_connector_key(session, "shopify")
        await emit_event(session, company_id=cid, entity_id=entity_id, entity_type="item",
                         event_type="shop.sync.enabled", data={}, actor_id=None, location_id=None,
                         source="api", idempotency_key=f"shop-sync:{entity_id}", metadata_={})
        await session.commit()
    await connect(session, cid, "shopify", _OUT)
    return cid, ConnectorContext(company_id=str(cid), access_token="shpat_test", store_handle=_STORE)


@pytest.fixture
def shared(monkeypatch):
    """New images reach the store by a short-lived link of their own."""
    monkeypatch.setattr("celerp.services.relay_share.mint_media_url",
                        AsyncMock(side_effect=lambda company_id, file: f"https://share.example.com/m/{file['id']}"))
    monkeypatch.setattr("celerp.services.attachments.company_file_size", AsyncMock(return_value=1024))


async def _push(ctx, store: Store):
    with respx.mock:
        respx.post(_GRAPHQL).mock(side_effect=store.reply)
        return await ShopifyConnector().sync_products_out(ctx)


def _link(state: dict) -> dict:
    from celerp.connectors.product_links import external_link_for_state
    return external_link_for_state(state, "shopify")


_MERCHANT = [("gid://shopify/MediaImage/11", "IMAGE"), ("gid://shopify/Video/12", "VIDEO"),
             ("gid://shopify/MediaImage/13", "IMAGE")]


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_a_new_image_is_added_beside_the_stores_other_media(connector_session):
    """An item holding one image pulled from the store and one added in Celerp: the new
    image joins the product, and the store's video and the image Celerp never pulled stay
    where they are. Shopify's replace-the-list operation is never used."""
    session = connector_session
    store = Store("801", title="Vase", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushKeeps", [dict(
        entity_id="item:v", product_id="801", variant_id="8011", sku="V-1", name="Vase",
        agreed={"sku": "V-1", "name": "Vase"},
        files=[_image("f11", hero=True, pulled="11"), _image("fnew")])])

    result = await _push(ctx, store)

    assert not result.errors and not result.attention, (result.errors, result.attention)
    assert "productSet" not in store.sent
    [added] = [m for m in store.media if m not in dict(_MERCHANT)]
    assert store.media == [m for m, _ in _MERCHANT] + [added]
    assert store.files[added]["filename"].startswith("celerp-image-fnew")
    assert _link(await item_state(session, cid, "item:v"))["media_ids"] == {"fnew": added.rsplit("/", 1)[-1]}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_an_earlier_desktop_pulled_is_never_named_by_its_stored_id(connector_session):
    """An image pulled by an earlier desktop holds the store's older image id, which is
    not a media id this store answers to: the push neither names it to the store nor
    uploads a copy of an image the product already shows."""
    session = connector_session
    store = Store("806", title="Cup", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushReleasedId", [dict(
        entity_id="item:c", product_id="806", variant_id="8061", sku="C-1", name="Cup",
        agreed={"sku": "C-1", "name": "Cup"}, files=[_image("fold", hero=True, pulled="1001")])])

    result = await _push(ctx, store)

    assert not result.errors and not result.attention, (result.errors, result.attention)
    assert "fileCreate" not in store.sent and "fileUpdate" not in store.sent, store.sent
    assert store.media == [m for m, _ in _MERCHANT]
    assert not _link(await item_state(session, cid, "item:c")).get("media_ids")


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_a_second_push_with_nothing_changed_sends_nothing(connector_session):
    """After a push, a run with no change in Celerp uploads nothing again, removes
    nothing and does not touch the title."""
    session = connector_session
    store = Store("802", title="Bowl", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushTwice", [dict(
        entity_id="item:b", product_id="802", variant_id="8021", sku="B-1", name="Bowl", sale_price=12.5,
        files=[_image("f11", hero=True, pulled="11"), _image("fnew")])])

    first = await _push(ctx, store)
    assert first.updated == 1 and not first.errors and not first.attention
    held, sent = list(store.media), len(store.sent)

    again = await _push(ctx, store)

    assert store.sent[sent:] == [] and store.media == held
    assert again.updated == 0 and not again.errors


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_variants_never_retitle_their_common_product(connector_session):
    """Two Celerp items are two variants of one Shopify product, each named product and
    variant as the import names them. Their prices go to their own variants; the product
    keeps its own title however often either is pushed or renamed."""
    from celerp.connectors.ownership import lock_connector_key
    from celerp.events.engine import emit_event

    session = connector_session
    store = Store("803", title="Mug", single=False, media=_MERCHANT)
    cid, ctx = await _company(session, "PushVariants", [
        dict(entity_id="item:ml", product_id="803", variant_id="8031", sku="M-L", name="Mug - Large",
             sale_price=15, agreed={"sku": "M-L", "name": "Mug - Large", "sale_price": 14}),
        dict(entity_id="item:ms", product_id="803", variant_id="8032", sku="M-S", name="Mug - Small",
             sale_price=11, agreed={"sku": "M-S", "name": "Mug - Small", "sale_price": 10})])

    result = await _push(ctx, store)
    assert not result.errors
    assert store.title == "Mug"
    assert store.prices == {"gid://shopify/ProductVariant/8031": "15", "gid://shopify/ProductVariant/8032": "11"}

    await lock_connector_key(session, "shopify")
    await emit_event(session, company_id=cid, entity_id="item:ml", entity_type="item", event_type="item.updated",
                     data={"fields_changed": {"name": {"old": "Mug - Large", "new": "Mug - Grande"}}},
                     actor_id=None, location_id=None, source="api", idempotency_key="rename:ml", metadata_={})
    await session.commit()
    for _ in range(2):
        assert not (await _push(ctx, store)).errors
    assert store.title == "Mug" and "productUpdate" not in store.sent
    assert store.media == [m for m, _ in _MERCHANT]


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_products_out_holds_a_conflicting_price(connector_session):
    """Both sides last agreed on 10; Celerp changed the price to 12 and the store to 9. The
    pull shows the conflict for a person to decide, so the push never sends Celerp's 12
    over the store's 9 while it waits: the store still reads 9 and the decision is left."""
    from celerp.connectors.base import ExternalImportRecord
    from celerp_inventory.services import upsert_external_product

    session = connector_session
    store = Store("805", title="Cup", single=True, media=[])
    store.prices["gid://shopify/ProductVariant/8051"] = "9"
    cid, ctx = await _company(session, "PushHeld", [dict(
        entity_id="item:c", product_id="805", variant_id="8051", sku="C-1", name="Cup", sale_price=12,
        agreed={"sku": "C-1", "name": "Cup", "sale_price": 10})])
    record = ExternalImportRecord()
    await upsert_external_product(str(cid), platform="shopify", product_id="805", variation_id="8051",
                                  sku="C-1", name="Cup", sale_price=9.0, record=record)
    assert [set(c["fields"]) for c in record.conflicts] == [{"sale_price"}]

    for _ in range(2):
        result = await _push(ctx, store)
        assert not result.errors, result.errors
    assert store.prices == {"gid://shopify/ProductVariant/8051": "9"}
    assert "productVariantsBulkUpdate" not in store.sent


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_a_single_variant_products_renamed_item_retitles_it(connector_session):
    """The ordinary rename still goes through by itself: an item that is its product's only
    variant renamed in Celerp renames the product, once."""
    session = connector_session
    store = Store("804", title="Plate", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushRename", [dict(
        entity_id="item:p", product_id="804", variant_id="8041", sku="P-1", name="Dinner plate",
        agreed={"sku": "P-1", "name": "Plate"})])

    assert not (await _push(ctx, store)).errors
    assert store.title == "Dinner plate"
    sent = len(store.sent)
    assert not (await _push(ctx, store)).errors
    assert store.sent[sent:] == []


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.parametrize("stops", [False, True], ids=["price refused", "Celerp stops at the price"])
@pytest.mark.asyncio
async def test_a_title_the_store_took_is_remembered_when_the_price_after_it_fails(connector_session, stops):
    """The store took the new title and the price after it did not go through. The person puts
    the old title back and corrects the price: the next run sends both, so the store shows what
    Celerp shows."""
    from celerp.connectors.ownership import lock_connector_key
    from celerp.events.engine import emit_event

    session = connector_session
    store = Store("810", title="Cup", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushHalf", [dict(
        entity_id="item:h", product_id="810", variant_id="8101", sku="H-1", name="Mug", sale_price=12,
        agreed={"sku": "H-1", "name": "Cup", "sale_price": 10})])
    if stops:
        store.stop_at = ("productVariantsBulkUpdate", 1)
        with pytest.raises(Stopped):
            await _push(ctx, store)
    else:
        store.refuse_price = True
        assert "Price is not allowed" in (await _push(ctx, store)).errors[0]
    assert store.title == "Mug" and store.prices == {}

    await lock_connector_key(session, "shopify")
    await emit_event(session, company_id=cid, entity_id="item:h", entity_type="item", event_type="item.updated",
                     data={"fields_changed": {"name": {"old": "Mug", "new": "Cup"},
                                              "sale_price": {"old": 12, "new": 11}}},
                     actor_id=None, location_id=None, source="api", idempotency_key="restore:h", metadata_={})
    await session.commit()
    assert not (await _push(ctx, store)).errors

    assert store.title == "Cup"
    assert store.prices == {"gid://shopify/ProductVariant/8101": "11"}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_added_before_a_stop_is_never_added_again(connector_session):
    """The first of two new images is on the product when Celerp stops at the second: the next
    run adds only the second, and the store holds one copy of each."""
    session = connector_session
    store = Store("811", title="Bowl", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushStopped", [dict(
        entity_id="item:b", product_id="811", variant_id="8111", sku="B-1", name="Bowl",
        agreed={"sku": "B-1", "name": "Bowl"}, files=[_image("fone", hero=True), _image("ftwo")])])
    store.stop_at = ("fileCreate", 2)
    with pytest.raises(Stopped):
        await _push(ctx, store)
    assert len(store.media) == len(_MERCHANT) + 1

    result = await _push(ctx, store)

    assert not result.errors and not result.attention
    assert sorted(store.files[m]["filename"] for m in store.media if m not in dict(_MERCHANT)) == [
        "celerp-image-fone.jpg", "celerp-image-ftwo.jpg"]
    assert sorted(_link(await item_state(session, cid, "item:b"))["media_ids"]) == ["fone", "ftwo"]


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_still_processing_is_added_once_it_is_ready(connector_session):
    """Shopify takes a new image and processes it later: the push records the image it
    created, does not count it as on the product yet, and the next run adds that same
    image once it is ready, creating no second copy."""
    session = connector_session
    store = Store("805", title="Jug", single=True, media=_MERCHANT)
    store.ready_after = 1
    cid, ctx = await _company(session, "PushPending", [dict(
        entity_id="item:j", product_id="805", variant_id="8051", sku="J-1", name="Jug",
        agreed={"sku": "J-1", "name": "Jug"}, files=[_image("fnew", hero=True)])])

    first = await _push(ctx, store)
    assert not first.errors and not first.attention
    assert store.media == [m for m, _ in _MERCHANT]
    assert not _link(await item_state(session, cid, "item:j")).get("media_ids")

    second = await _push(ctx, store)

    assert not second.errors and not second.attention
    assert store.sent.count("fileCreate") == 1
    [added] = [m for m in store.media if m not in dict(_MERCHANT)]
    assert _link(await item_state(session, cid, "item:j"))["media_ids"] == {"fnew": added.rsplit("/", 1)[-1]}


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_whose_reply_was_lost_is_found_not_sent_again(connector_session):
    """Shopify made the file but its reply never arrived: the next run finds that file by
    the name Celerp gave it and adds it, and the store holds one copy."""
    session = connector_session
    store = Store("806", title="Cup", single=True, media=_MERCHANT)
    store.lose_create = True
    cid, ctx = await _company(session, "PushLost", [dict(
        entity_id="item:c", product_id="806", variant_id="8061", sku="C-1", name="Cup",
        agreed={"sku": "C-1", "name": "Cup"}, files=[_image("fnew", hero=True)])])

    await _push(ctx, store)
    second = await _push(ctx, store)

    assert not second.errors and not second.attention
    assert store.sent.count("fileCreate") == 1
    assert len([f for f in store.files.values() if f["filename"].startswith("celerp-image-fnew")]) == 1
    assert len(store.media) == len(_MERCHANT) + 1


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_shopify_cannot_process_waits_alone(connector_session):
    """One image Shopify fails to process waits on a person with Shopify's reason; the
    other new image and the price change go through, and the next run tries only the
    failed image again."""
    session = connector_session
    store = Store("807", title="Tray", single=True, media=_MERCHANT)
    cid, ctx = await _company(session, "PushFailed", [dict(
        entity_id="item:t", product_id="807", variant_id="8071", sku="T-1", name="Tray", sale_price=20,
        agreed={"sku": "T-1", "name": "Tray", "sale_price": 18},
        files=[_image("fgood", hero=True), _image("fbad")])])
    store.fail = {"celerp-image-fbad.jpg"}

    result = await _push(ctx, store)

    assert store.prices == {"gid://shopify/ProductVariant/8071": "20"}
    assert [(e["id"], e["kind"]) for e in result.attention] == [("807", "image")]
    assert "Image could not be processed" in result.attention[0]["reason"]
    link = _link(await item_state(session, cid, "item:t"))
    assert list(link["media_ids"]) == ["fgood"]

    store.fail = set()
    created = store.sent.count("fileCreate")
    retried = await _push(ctx, store)
    assert not retried.attention
    assert store.sent.count("fileCreate") == created + 1
    assert sorted(_link(await item_state(session, cid, "item:t"))["media_ids"]) == ["fbad", "fgood"]


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_images_sharing_a_filename_each_reach_the_store(connector_session):
    """Two Celerp images both called photo.jpg are two images in the store, each found
    by its own name."""
    session = connector_session
    store = Store("808", title="Lamp", single=True, media=[])
    cid, ctx = await _company(session, "PushSameName", [dict(
        entity_id="item:l", product_id="808", variant_id="8081", sku="L-1", name="Lamp",
        agreed={"sku": "L-1", "name": "Lamp"},
        files=[_image("fa", hero=True, filename="photo.jpg"), _image("fb", filename="photo.jpg")])])

    assert not (await _push(ctx, store)).attention
    assert len(store.media) == 2
    assert len({store.files[m]["filename"] for m in store.media}) == 2
    assert sorted(_link(await item_state(session, cid, "item:l"))["media_ids"]) == ["fa", "fb"]


@pytest.mark.usefixtures("inside_execution", "shared")
@pytest.mark.asyncio
async def test_an_image_removed_in_celerp_leaves_the_product_and_only_it(connector_session):
    """An image Celerp sent, then removed from the item by a person, comes off the
    product; the store's own media stay, including an image pulled from the store that the
    person also removed in Celerp."""
    session = connector_session
    store = Store("809", title="Rug", single=True, media=[*_MERCHANT, ("gid://shopify/MediaImage/900", "IMAGE")])
    cid, ctx = await _company(session, "PushRemoved", [dict(
        entity_id="item:r", product_id="809", variant_id="8091", sku="R-1", name="Rug",
        agreed={"sku": "R-1", "name": "Rug"}, link={"media_ids": {"fsent": "900"}},
        files=[_image("f13", hero=True, pulled="13")])])

    result = await _push(ctx, store)

    assert not result.errors and not result.attention
    assert store.media == [m for m, _ in _MERCHANT]
    assert not _link(await item_state(session, cid, "item:r")).get("media_ids")
