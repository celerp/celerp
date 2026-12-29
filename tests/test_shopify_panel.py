# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify panel in Settings > Connectors reads the store link from Celerp Connect
(GET /shopify/link): an unlinked install offers Connect Shopify and Link a Shopify store;
a linked one shows the store and its scopes, with Unlink. Linking never asks about
billing: one press of Link sends one request with the code alone.

These run on the real database, through the app's own requests; Celerp Connect is the
relay's answers, mocked."""
from __future__ import annotations

import json
import re

import httpx
import pytest
import respx

from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("link_signed_in")]


@pytest.fixture
def link_signed_in(monkeypatch):
    """The installation signs in to Celerp Connect with its own credential, as the link calls do."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("celerp.gateway.state.fetch_relay_bearer", AsyncMock(return_value="instance-bearer"))

PAGE = "/settings/connectors/shopify"
SHOP = "review-store.myshopify.com"
CODE = "K7PM-4QXD-9T"

CONNECT = "Connect Shopify"
LINK = "Link a Shopify store"
UNLINK = "Unlink"


def _relay() -> str:
    from celerp.gateway.state import relay_http_url
    return relay_http_url()


def _link_state(shop=None, scopes=()) -> dict:
    return {"shop": shop, "instance_id": None, "scopes": list(scopes)}


def _linked() -> dict:
    return _link_state(SHOP, ["read_products", "read_inventory", "write_inventory"])


async def _page(owner, mock, state: dict) -> str:
    mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=state))
    page = await owner.ui.get(PAGE)
    assert page.status_code == 200, page.text
    return page.text


async def test_shopify_panel_unlinked_shows_actions(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        html = await _page(store_owner, mock, _link_state())
    assert CONNECT in html and LINK in html
    assert f">{UNLINK}<" not in html


async def test_shopify_panel_link_single_submit(store_owner):
    redeemed: list[dict] = []

    def redeem(request: httpx.Request) -> httpx.Response:
        redeemed.append(json.loads(request.content))
        return httpx.Response(200, json=_linked())

    with respx.mock(assert_all_called=False) as mock:
        html = await _page(store_owner, mock, _link_state())
        # The Link button disables itself while its one request is out.
        form = re.search(r'<form[^>]*hx-post="/settings/connectors/shopify/link"[^>]*>', html)
        assert form and "hx-disabled-elt=" in form.group(0)
        mock.post(f"{_relay()}/shopify/link/redeem").mock(side_effect=redeem)
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_linked()))

        # One press: one request with the code alone, and the panel shows the linked store.
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
    assert r.status_code == 200, r.text
    assert redeemed == [{"code": CODE}]
    assert SHOP in r.text and f">{UNLINK}<" in r.text


async def test_shopify_panel_linked_store_unlinks_in_one_press(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        linked = await _page(store_owner, mock, _linked())
        assert SHOP in linked and "read_inventory" in linked and f">{UNLINK}<" in linked
        sent: list[httpx.Request] = []

        def unlink(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={})

        mock.delete(url__startswith=f"{_relay()}/tokens/shopify").mock(side_effect=unlink)
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_link_state()))
        r = await store_owner.ui.post(f"{PAGE}/unlink")
    assert r.status_code == 200, r.text
    assert len(sent) == 1 and not sent[0].url.params
    assert CONNECT in r.text and LINK in r.text


BAD_CODE = "This code isn't valid or has expired. Get a new code."
LINKED_ELSEWHERE = "This store is linked to another Celerp workspace. Unlink it there or from this screen first."


@pytest.mark.parametrize("status,detail,words", [
    (400, BAD_CODE, BAD_CODE),
    (409, {"reason": "linked_elsewhere", "message": LINKED_ELSEWHERE}, LINKED_ELSEWHERE),
], ids=["bad_code", "linked_elsewhere"])
async def test_a_refused_link_keeps_the_panel_to_try_again(store_owner, status, detail, words):
    """A mistyped, used or taken code is refused with its reason, and the panel stays whole
    under it: the code field to try again and the store field to get a new code, in one panel."""
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=httpx.Response(status, json={"detail": detail}))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
    assert r.status_code == 200, r.text
    assert words.replace("'", "&#x27;") in r.text or words in r.text
    assert 'name="code"' in r.text and 'name="shop"' in r.text
    assert r.text.count('id="shopify-panel"') == 1


OTHER_SHOP = "other-store.myshopify.com"


async def test_the_workspace_refusal_names_the_unlink_button_in_each_language():
    """The way out the refusal names is the button the panel shows: in every
    language the refusal quotes that language's own label of the Shopify Unlink
    button, read from the same catalog the panel reads."""
    from pathlib import Path
    for path in sorted((Path(__file__).resolve().parents[1] / "ui/locales").glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        label = catalog["connectors.shopify_unlink"]
        refusal = catalog["connectors.shopify_workspace_linked_elsewhere"]
        assert label in refusal, (path.name, label, refusal)


async def test_a_workspace_linked_to_another_store_is_told_which_store_and_how_to_free_it(store_owner):
    """A code from a store while this workspace is already linked to another store is
    refused in Celerp's own words, naming the store that holds the workspace and
    Unlink in Celerp as the way to free it, not as a quote of what Celerp Connect said."""
    detail = {"reason": "workspace_linked_elsewhere", "store": OTHER_SHOP,
              "message": f"This Celerp workspace is already linked to {OTHER_SHOP}."}
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=httpx.Response(409, json={"detail": detail}))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
        api = await store_owner.api.post("/connectors/shopify/link/redeem", json={"code": CODE},
                                          headers={"Authorization": f"Bearer {store_owner.tok}"})
    assert r.status_code == 200, r.text
    assert OTHER_SHOP in r.text and "Settings &gt; Remote Access &gt; Website Sync" in r.text
    assert "Celerp Connect answered" not in r.text
    assert api.status_code == 409, api.text
    body = api.json()["detail"]
    assert body["message_key"] == "connectors.shopify_workspace_linked_elsewhere"
    assert body["params"] == {"store": OTHER_SHOP}
    assert body["reason"] == "workspace_linked_elsewhere"


async def _shopify_rows(real_engine, cid: str):
    import sqlalchemy as sa
    from celerp.models.connector_config import ConnectorConfig
    from celerp.models.connector_first_sync import ConnectorFirstSync
    from migration_support import maker

    async with maker(real_engine)() as s:
        config = (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == cid, ConnectorConfig.connector == "shopify"))).one_or_none()
        first = (await s.scalars(sa.select(ConnectorFirstSync).where(
            ConnectorFirstSync.company_id == cid, ConnectorFirstSync.connector == "shopify"))).one_or_none()
    return config, first


async def test_a_store_linked_by_code_can_start_its_first_import(store_owner, real_engine):
    """A company with no Shopify connection links a store with the code its Shopify app
    showed: the company now owns the Shopify connection here, with its first sync waiting
    for the person to review it, so importing can start from the panel."""
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=httpx.Response(200, json=_linked()))
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_linked()))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
    assert r.status_code == 200, r.text
    config, first = await _shopify_rows(real_engine, store_owner.cid)
    assert config is not None
    assert first is not None and first.state == "pending"


def _follower(html: str, trigger: str) -> str | None:
    found = re.search(rf'<div[^>]*hx-post="([^"]+/follow)"[^>]*hx-trigger="{trigger}"', html)
    return found and found[1]


async def test_the_first_linked_store_brings_its_review_without_a_reload(store_owner):
    """The page of a company with no Shopify connection holds the panel alone. Once the code
    is taken, the page comes back by itself with the first sync to review."""
    review = "/settings/connectors/shopify/first-sync"
    with respx.mock(assert_all_called=False) as mock:
        assert review not in await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=httpx.Response(200, json=_linked()))
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_linked()))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
        follow = _follower(r.text, "load")
        assert follow, r.text
        answer = await store_owner.ui.post(follow)
        page = await _page(store_owner, mock, _linked())
    assert answer.headers.get("HX-Refresh") == "true"
    assert review in page


async def test_coming_back_from_shopify_shows_the_store_linked_there(store_owner):
    """The code Celerp showed is used in Shopify Admin. When the person comes back the page
    keeps the code while no store is linked, and shows the store's review once one is."""
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/codes").mock(return_value=httpx.Response(200, json={
            "code": CODE, "url": f"https://admin.shopify.com/store/review-store/apps/celerp/connect?link={CODE}"}))
        r = await store_owner.ui.post(f"{PAGE}/connect", data={"shop": SHOP})
        assert CODE in r.text
        follow = _follower(r.text, "focus from:window")
        assert follow, r.text
        before = await store_owner.ui.post(follow)
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_linked()))
        after = await store_owner.ui.post(follow)
    assert (before.status_code, before.headers.get("HX-Refresh")) == (204, None)
    assert after.headers.get("HX-Refresh") == "true"


async def test_a_refused_code_connects_nothing(store_owner, real_engine):
    """A code Celerp Connect refuses leaves the company with no Shopify connection."""
    with respx.mock(assert_all_called=False) as mock:
        await _page(store_owner, mock, _link_state())
        mock.post(f"{_relay()}/shopify/link/redeem").mock(
            return_value=httpx.Response(400, json={"detail": BAD_CODE}))
        r = await store_owner.ui.post(f"{PAGE}/link", data={"code": CODE})
    assert r.status_code == 200, r.text
    assert await _shopify_rows(real_engine, store_owner.cid) == (None, None)
