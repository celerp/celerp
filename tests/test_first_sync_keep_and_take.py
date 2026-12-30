# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The choice made for the products a first sync finds in Celerp holds for every one of
them, whether it was found by its SKU, by the link of an earlier connection or by the import
of an older release. "Link, keep Celerp values" leaves each value as it was, now and in the
syncs that follow, while what the store changes later still comes in. "Link, take the
store's values" can be undone: every value it replaced comes back."""
from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from connector_test_support import add_item, connected, item_state
from migration_support import real_client, real_engine  # noqa: F401
from test_first_sync_recovery import DIRECTIONS as TAKE_IN, _execute, _first_sync, _retry, _started, store  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401
from test_first_sync_sends_what_it_shows import _link, _woo_product, shopify, shops, woo  # noqa: F401
from test_first_sync_undo import REVIEWED, UNDO, _headers

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running")]

VALUES = ("sku", "name", "description", "sale_price", "retail_price", "quantity")
BOTH_WAYS = {"products": "both", "stock": "outbound"}
IN_ONLY = {"products": "inbound"}
WAYS = pytest.mark.parametrize("directions", [BOTH_WAYS, IN_ONLY], ids=["both_ways", "in_only"])
PLATFORMS = pytest.mark.parametrize("platform", ["woocommerce", "shopify"])

# The store has SKU S-1, "Ring", "store text" (Shopify has no text to give), 50.00 and 4 in
# stock. Each value of Celerp's is another one, and its Retail price is not its sale price.
MINE = {"name": "Mine", "description": "mine", "sale_price": 9, "retail_price": 12, "quantity": 1}
STORES = {"sku": "S-1", "name": "Ring", "description": "store text", "sale_price": 50}
OWN = {"sku": "R-1", "name": "Mine", "description": "mine", "sale_price": 9}
OLDER = {"sku": "Q-1", "name": "Older", "description": "older text", "sale_price": 30}

# How the item is found: its SKU, and its link (the values the link last agreed on, None for
# a link that has none) or the key of an older release's import.
FOUND = {
    "by_sku": ("s-1", "none", None),
    "older_link": ("S-1", "link", None),
    "older_link_other_sku": ("R-1", "link", None),
    "older_import": ("S-1", "import", None),
    "agreed_then_changed_in_the_store": ("R-1", "link", OWN),
    "agreed_then_changed_in_celerp": ("R-1", "link", STORES),
    "agreed_then_changed_in_both": ("R-1", "link", OLDER),
    "agreed_on_the_name_only": ("R-1", "link", {"name": "Mine"}),
}


def _tie(platform: str, how: str, agreed: dict | None) -> dict:
    if how == "none":
        return {}
    product, variant = (101, 1011) if platform == "shopify" else (1, None)
    if how == "import":
        return {"idempotency_key": ":".join(str(p) for p in (platform, product, variant) if p)}
    return _link(platform, product, variant, agreed=agreed)


@pytest.fixture
def side(store_owner, woo, shopify):
    """One store holding one product, and the item of Celerp that leads to it."""
    class Side:
        async def setup(self, platform: str, found: str, **fields) -> None:
            self.platform = platform
            self.store = {"woocommerce": woo, "shopify": shopify}[platform]
            if platform == "shopify":
                self.store.products[101] = {1011: {"sku": "S-1", "price": "50.00", "stock": 4}}
            else:
                self.store.products.append(_woo_product(1, "S-1"))
            sku, how, agreed = FOUND[found]
            await self.store.add("item:a", sku, **fields, **_tie(platform, how, agreed))
            self.before = await self.values()

        async def state(self) -> dict:
            from celerp.db import get_session_ctx

            async with get_session_ctx() as session:
                return await item_state(session, store_owner.cid, "item:a")

        async def values(self) -> dict:
            state = await self.state()
            return {key: state.get(key) for key in VALUES}

        async def first_sync(self, match: str, directions: dict) -> None:
            preview = await self.store.start(match, directions)
            assert [row["entity_id"] for row in preview["matches"]] == ["item:a"], preview
            from celerp.db import get_session_ctx

            async with get_session_ctx() as session:
                state = await session.scalar(sa.text(
                    "SELECT state FROM connector_first_syncs WHERE company_id = :c"), {"c": store_owner.cid})
            assert state == "completed"

        async def sync(self) -> None:
            from celerp.connectors import registry
            from celerp.connectors.sync_runner import run_connector_sync

            await run_connector_sync(registry.get(self.platform), store_owner.cid, purpose="manual_sync")

        async def undo(self):
            return await store_owner.api.post(f"/connectors/{self.platform}/first-sync/undo-links",
                                              headers={"Authorization": f"Bearer {store_owner.tok}"})

        async def edit(self, field: str, value) -> None:
            r = await store_owner.api.patch("/items/item:a", headers={"Authorization": f"Bearer {store_owner.tok}"},
                                            json={"fields_changed": {field: {
                                                "old": (await self.state()).get(field), "new": value}}})
            assert r.status_code == 200, r.text

        async def waiting(self) -> dict:
            """The fields of the item that wait on a person, with both values."""
            from celerp.connectors.sync_runner import attention_entries

            entries = await attention_entries(store_owner.cid, self.platform, "products")
            return {k: v for e in entries if e.get("kind") == "conflict" for k, v in e["fields"].items()}

    return Side()


@PLATFORMS
@WAYS
@pytest.mark.parametrize("found", list(FOUND))
async def test_keep_leaves_every_value_of_celerp(side, platform, directions, found):
    await side.setup(platform, found, **MINE)
    await side.first_sync("keep", directions)
    assert await side.values() == side.before


@pytest.mark.parametrize("found", ["by_sku", "older_link"])
@pytest.mark.parametrize("field", ["name", "description", "sale_price", "retail_price"])
async def test_keep_leaves_the_one_value_that_differs(side, found, field):
    """The rest is what the store has. An item with a Retail price alone gets no sale price."""
    fields = {"name": "Ring", "description": "store text", "sale_price": 50, "quantity": 4, field: MINE[field]}
    if field == "retail_price":
        del fields["sale_price"]
    await side.setup("woocommerce", found, **fields)
    await side.first_sync("keep", IN_ONLY)
    assert await side.values() == side.before


@PLATFORMS
@WAYS
@pytest.mark.parametrize("found", list(FOUND))
async def test_what_take_replaced_comes_back(side, platform, directions, found):
    await side.setup(platform, found, **MINE)
    await side.first_sync("take", directions)
    taken = await side.values()
    if FOUND[found][2] is None:  # no agreed values: nothing says Celerp's are newer
        assert (taken["sku"], taken["name"], taken["sale_price"]) == ("S-1", "Ring", 50), taken
    r = await side.undo()
    if taken != side.before:
        assert r.status_code == 200 and r.json()["kept"] == [], (r.text, taken)
    assert await side.values() == side.before


@pytest.mark.parametrize("found", ["by_sku", "older_link"])
async def test_take_undone_leaves_a_retail_price_alone_as_it_was(side, found):
    """The item had no sale price: the one taken goes, and its Retail price is its own again."""
    await side.setup("woocommerce", found, name="Mine", retail_price=12, quantity=1)
    await side.first_sync("take", IN_ONLY)
    assert (await side.values())["sale_price"] == 50
    r = await side.undo()
    assert r.status_code == 200, r.text
    assert await side.values() == side.before


@pytest.mark.parametrize("found", ["by_sku", "older_link", "older_import"])
async def test_undo_keeps_a_value_changed_after_the_take(side, found):
    await side.setup("woocommerce", found, **MINE)
    await side.first_sync("take", IN_ONLY)
    await side.edit("name", "Renamed since")
    r = await side.undo()
    assert r.status_code == 200, r.text
    assert await side.values() == {**side.before, "name": "Renamed since"}
    assert [(k["entity_id"], k["fields"]) for k in r.json()["kept"]] == [
        ("item:a", {"name": {"before": "Mine", "current": "Renamed since"}})]


@WAYS
@pytest.mark.parametrize("found", ["by_sku", "older_link", "older_import", "agreed_then_changed_in_the_store"])
async def test_after_keep_a_later_sync_brings_in_what_the_store_changes(side, directions, found):
    """The description was the same on both sides. What was kept stays kept."""
    await side.setup("woocommerce", found, **{**MINE, "description": "store text"})
    await side.first_sync("keep", directions)
    await side.sync()
    assert await side.values() == side.before
    side.store.products[0]["description"] = "new store text"
    await side.sync()
    assert await side.values() == {**side.before, "description": "new store text"}


@pytest.mark.parametrize("found", ["by_sku", "older_link", "older_import"])
async def test_after_keep_both_ways_a_kept_name_follows_the_store_again(side, found):
    """The store was sent the kept name, so both sides hold it until the store changes it."""
    await side.setup("woocommerce", found, **MINE)
    await side.first_sync("keep", BOTH_WAYS)
    assert side.store.products[0]["name"] == "Mine"
    side.store.products[0]["name"] = "Renamed in the store"
    await side.sync()
    assert await side.values() == {**side.before, "name": "Renamed in the store"}


@pytest.mark.parametrize("found", ["by_sku", "older_link", "older_import"])
async def test_after_keep_in_only_a_store_change_to_a_kept_name_waits_on_a_person(side, found):
    await side.setup("woocommerce", found, **MINE)
    await side.first_sync("keep", IN_ONLY)
    side.store.products[0]["name"] = "Renamed in the store"
    await side.sync()
    assert await side.values() == side.before
    assert await side.waiting() == {"name": {"celerp": "Mine", "remote": "Renamed in the store"}}


async def test_an_ordinary_sync_of_a_connected_store_takes_what_the_store_changed(side, store_owner, shops):
    """No first sync and no choice: only the values the store changed since they agreed."""
    await side.setup("woocommerce", "agreed_then_changed_in_the_store", **MINE)
    await shops.connect("woocommerce", "https://store.example.com", IN_ONLY)
    async with _session() as session:
        await session.execute(sa.text("UPDATE connector_first_syncs SET state = 'completed' WHERE company_id = :c"),
                              {"c": store_owner.cid})
        await session.commit()
    await side.sync()
    assert await side.values() == {**side.before, **STORES, "retail_price": 50}


@pytest.mark.parametrize("match", ["keep", "take"])
async def test_an_item_whose_sync_was_stopped_is_left_alone(side, match):
    link = _link("woocommerce", 1)
    link["external_links"]["woocommerce"]["sync_enabled"] = False
    await side.setup("woocommerce", "by_sku", **MINE, **link)
    await side.first_sync(match, IN_ONLY)
    assert await side.values() == side.before


def _session():
    from celerp.db import get_session_ctx

    return get_session_ctx()


async def _older_links_taken(name: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A first sync that took the store's values onto item:match2, which an earlier
    connection linked to the store's product 2, and that pulled the product's image."""
    cid = await _started(name, TAKE_IN, reviewed=REVIEWED)
    async with _session() as session:
        await add_item(session, cid, "item:match2", "NEW-1", name="Own second", sale_price=2.0,
                       **_link("woocommerce", 2))
        uid = await session.scalar(sa.text("SELECT user_id FROM user_companies WHERE company_id = :c"), {"c": cid})
        await session.commit()
    await _execute(cid)
    assert (await _first_sync(cid)).state == "completed"
    return cid, uid


async def _second(cid) -> dict:
    async with _session() as session:
        return await item_state(session, cid, "item:match2")


async def test_undo_removes_the_image_pulled_onto_an_item_linked_before(real_engine, real_client, store):
    cid, uid = await _older_links_taken("TakeImage")
    assert [f["id"] for f in (await _second(cid)).get("files") or []] == ["pulled1"]
    r = await real_client.post(UNDO, headers=await _headers(real_engine, cid, uid))
    assert r.status_code == 200, r.text
    state = await _second(cid)
    assert (state["name"], state["sale_price"], state.get("files") or []) == ("Own second", 2.0, [])


async def test_a_retried_take_still_remembers_celerps_own_values(real_engine, real_client, store):
    """The retry finds the store's values on the item already: they are not what it had."""
    cid, uid = await _older_links_taken("TakeRetried")
    async with _session() as session:
        await session.execute(sa.text(
            "UPDATE connector_first_syncs SET state = 'failed', progress = CAST(:p AS json) WHERE company_id = :c"),
            {"c": str(cid), "p": '{"products": {"state": "failed"}}'})
        await session.commit()
    await _retry(cid)
    await _execute(cid)
    assert (await _second(cid))["name"] == "New in store"
    r = await real_client.post(UNDO, headers=await _headers(real_engine, cid, uid))
    assert r.status_code == 200, r.text
    state = await _second(cid)
    assert (state["name"], state["sale_price"]) == ("Own second", 2.0)
