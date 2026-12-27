# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""On a Celerp with no Connect plan the relay gives no Connect session, so the installation
signs in to Celerp Connect only with its own credential. Releasing the Shopify connection
(Unlink in the panel, Disconnect on the card, Cancel of a started link) must sign in the
same way linking does, or the claim stays and every other company is refused Shopify.

The relay mock applies Celerp Connect's own rule (Bearer or a non-empty session) instead of
answering any request."""
from __future__ import annotations

import httpx
import pytest
import respx

from test_shopify_link_ownership import (  # noqa: F401 - fixtures
    SHOP, _cloud, _config, _h, _redeem, _relay, _signed_in, _view, instance_key)
from migration_support import real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_connect_session(monkeypatch):
    """Free tier: the gateway's hello carried no session token."""
    from celerp.gateway import state
    monkeypatch.setattr(state, "_session_token", "")


async def test_free_celerp_unlinks_the_store_it_linked(store_owner, real_engine):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/revision").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revision": "rev-1"})))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revoked": True, "platform": "shopify"})))
        u = await store_owner.api.delete("/connectors/shopify/link", headers=_h(store_owner.tok))
    assert u.status_code == 200 and u.json().get("ok", True), u.text
    assert gone.call_count == 1, "the relay was never asked to unlink the store (no credential sent)"
    assert await _config(real_engine, store_owner.cid) is None


async def test_free_celerp_disconnects_its_shopify_card(store_owner, real_engine):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/revision").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revision": "rev-1"})))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revoked": True, "platform": "shopify"})))
        d = await store_owner.api.delete("/connectors/shopify/credentials?force=true", headers=_h(store_owner.tok))
    assert d.status_code == 200 and d.json().get("ok"), d.text
    assert gone.call_count == 1


async def test_free_celerp_cancels_a_started_link(store_owner, real_engine):
    """Connect Shopify claims the connection before any code is spent; the panel's Cancel
    must give the claim back. The relay has no link for it (404 to a signed-in caller) and
    ends the code that was shown."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/codes").mock(
            return_value=httpx.Response(200, json={"code": "K7PM-4QXD-9T", "url": "https://admin.shopify.com/store/x"}))
        p = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": SHOP}, headers=_h(store_owner.tok))
        assert p.status_code == 200, p.text
        assert await _config(real_engine, store_owner.cid) is not None
        mock.get(f"{_relay()}/tokens/shopify/revision").mock(
            side_effect=_signed_in(httpx.Response(404, json={"detail": "No shopify connection found"})))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revoked": False, "platform": "shopify"})))
        d = await store_owner.api.delete("/connectors/shopify/credentials", headers=_h(store_owner.tok))
    assert d.status_code == 200 and d.json().get("ok"), d.text
    assert gone.call_count == 1
    assert await _config(real_engine, store_owner.cid) is None
