"""A Shopify store linked to a Celerp with no Connect plan, whose shop the relay grants sync
to, syncs: every relay read on the sync leg signs in the way linking does (the live Connect
session, else the installation's own Bearer, which the relay accepts on its token routes),
and the relay, not a local session guard, decides whether the store syncs. WooCommerce keeps
the Connect paywall and its words."""
from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from test_shopify_link_ownership import CODE, SHOP, _cloud, _relay, _signed_in, instance_key  # noqa: F401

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
        data = await relay_token._relay_read("shopify", "/tokens/shopify/access-token")
    assert data["access_token"] == "shpat_x"


from test_shopify_link_ownership import _h, _redeem, _view  # noqa: E402,F401
from migration_support import real_client, real_engine  # noqa: E402,F401
from connector_test_support import connected  # noqa: E402
from test_first_sync_requests import _settled, store_owner  # noqa: E402,F401
from celerp.services import background  # noqa: E402
from ui.i18n import t  # noqa: E402


def _empty_store(request: httpx.Request) -> httpx.Response:
    """The store's Admin GraphQL answer for a store with nothing in it: every list the
    query reads is empty."""
    import json
    import re
    query = json.loads(request.content)["query"]
    empty = {"nodes": [], "edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    return httpx.Response(200, json={"data": {f: empty for f in re.findall(r"(\w+)\s*[({]", query)}})


async def test_free_celerp_linked_store_reaches_first_sync(store_owner):
    """After linking (which works on a free Celerp), the first sync runs from its preview and
    Sync now succeeds, though the relay never issues a Connect session there."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/access-token").mock(side_effect=_signed_in(
            httpx.Response(200, json={"platform": "shopify", "access_token": "shpat_x", "store_handle": SHOP})))
        store = mock.post(f"https://{SHOP}/admin/api/2026-10/graphql.json").mock(side_effect=_empty_store)
        p = await store_owner.api.get("/connectors/shopify/first-sync/preview", headers=_h(store_owner.tok))
        assert p.status_code == 200, p.text
        before = set(background._BG_TASKS)
        f = await store_owner.api.post("/connectors/shopify/first-sync", headers=_h(store_owner.tok), json={
            "directions": p.json()["directions"], "match": "keep", "preview_version": p.json()["version"]})
        assert f.is_success, f.text
        await asyncio.wait_for(_settled(set(background._BG_TASKS) - before), 30)
        s = await store_owner.api.post("/connectors/shopify/sync", headers=_h(store_owner.tok),
                                       json={"entity": "products"})
    assert s.status_code == 200 and s.json()["ok"], s.text
    assert store.calls and all(
        c.request.headers["X-Shopify-Access-Token"] == "shpat_x" for c in store.calls)


# How the sign-in to Celerp Connect ends: refused (no credential, or /auth/token refuses it),
# or not answered (any other status, a reply with no bearer, or no connection).
_REFUSED = {"none": None, "401": httpx.Response(401), "403": httpx.Response(403)}
_OUTAGE = {"429": httpx.Response(429), "502": httpx.Response(502, text="Bad gateway"),
           "503": httpx.Response(503), "no bearer": httpx.Response(200, json={}),
           "connection error": httpx.ConnectError("down")}

# What the person reads for each: (refused, outage), each (status, message key).
_WORDS = {
    "preview": ((409, "error.connector_not_connected"), (502, "error.relay_unreachable")),
    "sync": ((409, "connectors.fail_not_connected"), (409, "connectors.fail_relay_unavailable")),
    "link": ((401, "error.relay_signed_out"), (502, "error.relay_unreachable")),
    "release": ((200, "error.relay_signed_out"), (200, "error.connector_disconnect_unconfirmed")),
}


async def _ask(store_owner, caller: str) -> httpx.Response:
    api, h = store_owner.api, _h(store_owner.tok)
    if caller == "preview":
        return await api.get("/connectors/shopify/first-sync/preview", headers=h)
    if caller == "sync":
        return await api.post("/connectors/shopify/sync", json={"entity": "products"}, headers=h)
    if caller == "link":
        return await api.post("/connectors/shopify/link/redeem", json={"code": CODE}, headers=h)
    return await api.delete("/connectors/shopify/credentials", headers=h)


@pytest.mark.parametrize("caller", _WORDS)
@pytest.mark.parametrize("sign_in", [*_REFUSED, *_OUTAGE])
async def test_a_refused_sign_in_and_an_outage_are_told_apart(store_owner, monkeypatch, caller, sign_in):
    """A Celerp that cannot sign in is told so; one whose Celerp Connect did not answer the
    sign-in is told that, never to connect or sign in again."""
    from celerp.config import settings
    if caller != "link":
        await connected(store_owner.cid, "shopify", {"products": "inbound"},
                        first_sync="pending" if caller == "preview" else "completed")
    status, key = _WORDS[caller][sign_in in _OUTAGE]
    if sign_in == "none":
        monkeypatch.setattr(settings, "gateway_token", "")
        if caller == "link":
            key = "error.connect_account_first"
    with respx.mock(assert_all_called=False) as mock:
        answer = {**_REFUSED, **_OUTAGE}[sign_in]
        if answer is not None:
            mock.post(f"{_relay()}/auth/token").mock(side_effect=[answer])
        r = await _ask(store_owner, caller)
    detail = r.json()["detail"]
    said = detail["message"] if isinstance(detail, dict) else detail
    assert (r.status_code, said) == (status, t(key, "en", service="Shopify"))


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
