"""A Shopify store linked to a Celerp with no Connect plan, whose shop the relay grants sync
to, syncs: every relay read on the sync leg signs in the way linking does (the live Connect
session, else the installation's own Bearer, which the relay accepts on its token routes),
and the relay, not a local session guard, decides whether the store syncs. WooCommerce keeps
the Connect paywall and its words."""
from __future__ import annotations

import httpx
import pytest
import respx

from test_shopify_link_ownership import SHOP, _cloud, _relay, _signed_in, instance_key  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_connect_session(monkeypatch):
    from celerp.gateway import state
    monkeypatch.setattr(state, "_session_token", "")


async def _owned(*_a, **_k):
    return True


async def test_free_celerp_linked_store_gets_its_sync_token(monkeypatch):
    from celerp.connectors import ownership, relay_token
    monkeypatch.setattr(ownership, "connector_owned_by_company", _owned)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        read = mock.get(f"{_relay()}/tokens/shopify/access-token").mock(side_effect=_signed_in(
            httpx.Response(200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": SHOP})))
        try:
            ctx = await relay_token.fetch_context("c1", "shopify")
        except relay_token.RelaySignedOut as exc:
            pytest.fail(f"a store the relay grants sync to is refused on a free Celerp: {exc!r} "
                        f"(relay asked {read.call_count} times)")
    assert ctx is not None and ctx.access_token == "shpat_x"


async def test_free_celerp_relay_read_signs_in(monkeypatch):
    """The read itself: with no session, _relay_read must still sign in (the Bearer)."""
    from celerp.connectors import relay_token
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.get(f"{_relay()}/tokens/shopify/access-token").mock(side_effect=_signed_in(
            httpx.Response(200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": SHOP})))
        data = await relay_token._relay_read("shopify", "access-token")
    assert data["access_token"] == "shpat_x"


from test_shopify_link_ownership import _h, _redeem, _view  # noqa: E402,F401
from migration_support import real_client, real_engine  # noqa: E402,F401
from test_first_sync_requests import store_owner  # noqa: E402,F401


def _empty_store(request: httpx.Request) -> httpx.Response:
    """The store's Admin GraphQL answer for a store with nothing in it: every list the
    query reads is empty."""
    import json
    import re
    query = json.loads(request.content)["query"]
    empty = {"nodes": [], "edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    return httpx.Response(200, json={"data": {f: empty for f in re.findall(r"(\w+)\s*[({]", query)}})


async def test_free_celerp_linked_store_reaches_first_sync(store_owner):
    """After linking (which works on a free Celerp), the first-sync preview and Sync now
    must not be refused for lack of a Connect session the relay never issues there."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/access-token").mock(side_effect=_signed_in(
            httpx.Response(200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": SHOP})))
        store = mock.post(f"https://{SHOP}/admin/api/2026-10/graphql.json").mock(side_effect=_empty_store)
        p = await store_owner.api.get("/connectors/shopify/first-sync/preview", headers=_h(store_owner.tok))
        s = await store_owner.api.post("/connectors/shopify/sync", headers=_h(store_owner.tok))
    assert p.status_code != 401, f"first-sync preview refused: {p.status_code} {p.text[:200]}"
    assert s.status_code != 401, f"Sync now refused: {s.status_code} {s.text[:200]}"
    assert store.calls and all(
        c.request.headers["X-Shopify-Access-Token"] == "shpat_x" for c in store.calls)


async def test_free_celerp_scheduled_sync_asks_the_relay(monkeypatch):
    """A scheduled sync admits the store on the relay's answer, not refused not_connected
    before the relay is asked."""
    from celerp.connectors import ownership
    from celerp.connectors.execution import store_context
    monkeypatch.setattr(ownership, "connector_owned_by_company", _owned)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        read = mock.get(f"{_relay()}/tokens/shopify/access-token").mock(side_effect=_signed_in(
            httpx.Response(200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": SHOP})))
        ctx = await store_context("c1", "shopify")
    assert read.call_count == 1 and ctx.access_token == "shpat_x"


async def test_free_celerp_woocommerce_keeps_the_connect_paywall(store_owner):
    """WooCommerce is paid through Connect: with no Connect session its sync is still
    refused with the words that say to connect Celerp Connect first."""
    s = await store_owner.api.post("/connectors/woocommerce/sync", headers=_h(store_owner.tok))
    assert s.status_code == 401, s.text
    assert s.json()["detail"]["message_key"] == "error.connect_account_first"
