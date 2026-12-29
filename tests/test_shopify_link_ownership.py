# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The Shopify store link and the company that owns the Shopify connection here are one
decision. Linking (from either side) claims the connection for the company that started
it before any code is spent; unlinking releases it as Disconnect does; reading, starting
or ending the link is refused for a company that does not own it. The link works for an
installation with no Connect session, signed in with its own credential, so a store on a
Shopify-billed plan can link a free Celerp.

These run on the real database through the app's own requests; Celerp Connect is mocked."""
from __future__ import annotations

import re

import httpx
import pytest
import respx
import sqlalchemy as sa

from company_backup_support import company, owner, token
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio

SHOP = "review-store.myshopify.com"
OTHER = "other-store.myshopify.com"
CODE = "K7PM-4QXD-9T"
BEARER = "instance-bearer"


def _relay() -> str:
    from celerp.gateway.state import relay_http_url
    return relay_http_url()


def _view(shop=None) -> dict:
    return {"shop": shop, "instance_id": None, "scopes": ["read_products"] if shop else []}


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def instance_key(monkeypatch):
    """The installation holds its own credential; no Connect session unless a test adds one."""
    from celerp.config import settings
    monkeypatch.setattr(settings, "gateway_token", "instance-key")


def _cloud(mock) -> None:
    mock.post(f"{_relay()}/auth/token").mock(
        return_value=httpx.Response(200, json={"access_token": BEARER, "instance_id": "iid"}))


def _authed(request: httpx.Request) -> bool:
    """Celerp Connect's rule for the link and /tokens routes: the installation's Bearer, or
    a non-empty live Connect session."""
    if request.headers.get("Authorization") == f"Bearer {BEARER}":
        return True
    return bool(request.headers.get("X-Session-Token", "").strip()
                and request.headers.get("X-Instance-ID", "").strip())


def _signed_in(answer: httpx.Response):
    """A relay route that answers *answer* to a signed-in caller and 401 to anyone else."""
    def handler(request):
        if not _authed(request):
            return httpx.Response(401, json={"detail": "Invalid or expired token"})
        return answer
    return handler


async def _config(real_engine, cid: str):
    from celerp.models.connector_config import ConnectorConfig
    async with maker(real_engine)() as s:
        return (await s.scalars(sa.select(ConnectorConfig).where(
            ConnectorConfig.company_id == cid, ConnectorConfig.connector == "shopify"))).one_or_none()


async def _first_state(real_engine, cid: str):
    from celerp.models.connector_first_sync import ConnectorFirstSync
    async with maker(real_engine)() as s:
        row = (await s.scalars(sa.select(ConnectorFirstSync).where(
            ConnectorFirstSync.company_id == cid, ConnectorFirstSync.connector == "shopify"))).one_or_none()
    return row.state if row is not None else None


async def _other_company(real_engine, store_owner):
    """A second company of the same installation, run by its own integrations manager."""
    user = await owner(real_engine, email="other-manager@example.com", name="Other Manager")
    cid = await company(real_engine, user, "Other Trading", "other-marker")
    return str(cid), await token(real_engine, user, cid)


async def _redeem(api, tok, mock, answer):
    route = mock.post(f"{_relay()}/shopify/link/redeem").mock(return_value=answer)
    r = await api.post("/connectors/shopify/link/redeem", json={"code": CODE}, headers=_h(tok))
    return r, route


async def test_free_install_links_shopify_paid_store(store_owner, real_engine):
    """With no Connect session, Link redeems the code with the installation's own
    credential and the company owns the Shopify connection, its first sync to review."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, route = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
    assert r.status_code == 200, r.text
    assert r.json()["shop"] == SHOP
    assert route.call_count == 1
    assert route.calls[0].request.headers["Authorization"] == f"Bearer {BEARER}"
    assert await _config(real_engine, store_owner.cid) is not None
    assert await _first_state(real_engine, store_owner.cid) == "pending"


async def test_free_install_reads_and_mints_with_its_own_credential(store_owner):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        read = mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view()))
        mint = mock.post(f"{_relay()}/shopify/link/codes").mock(
            return_value=httpx.Response(200, json={"code": CODE, "url": "https://admin.shopify.com/store/x"}))
        g = await store_owner.api.get("/connectors/shopify/link", headers=_h(store_owner.tok))
        p = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": SHOP}, headers=_h(store_owner.tok))
    assert g.status_code == 200 and p.status_code == 200, (g.text, p.text)
    assert read.calls[0].request.headers["Authorization"] == f"Bearer {BEARER}"
    assert mint.calls[0].request.headers["Authorization"] == f"Bearer {BEARER}"


async def test_store_side_redeem_of_desktop_code_connects_company(store_owner, real_engine):
    """Connect Shopify here, then the code redeemed in Shopify: the company that asked for
    the code owns the Shopify connection, its first sync waiting for review, the same as a
    code pasted here."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/codes").mock(
            return_value=httpx.Response(200, json={"code": CODE, "url": "https://admin.shopify.com/store/x"}))
        r = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": SHOP}, headers=_h(store_owner.tok))
    assert r.status_code == 200, r.text
    assert await _config(real_engine, store_owner.cid) is not None
    assert await _first_state(real_engine, store_owner.cid) == "pending"


async def test_a_refused_mint_connects_nothing(store_owner, real_engine):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/codes").mock(
            return_value=httpx.Response(429, json={"detail": "Too many codes, try again in a minute."}))
        r = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": SHOP}, headers=_h(store_owner.tok))
    assert r.status_code == 429, r.text
    assert await _config(real_engine, store_owner.cid) is None


@pytest.mark.parametrize("field, status, key", [
    ("shop", 422, "connectors.shopify_address_needed"), ("code", 502, None)])
async def test_an_address_that_is_not_a_shopify_one_is_told_which_to_use(store_owner, real_engine, field, status, key):
    """Celerp Connect refuses a store's own domain by naming the field: the person reads which
    address to enter. Another field refused is not blamed on the address."""
    refusal = {"detail": [{"loc": ["body", field], "msg": "Value error", "type": "value_error"}]}
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/codes").mock(return_value=httpx.Response(422, json=refusal))
        r = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": "mystore.com"},
                                       headers=_h(store_owner.tok))
    assert r.status_code == status, r.text
    detail = r.json()["detail"]
    if key:
        assert detail["message_key"] == key
        assert "mystore.myshopify.com" in detail["message"]
    else:
        assert "myshopify.com" not in str(detail)
    assert await _config(real_engine, store_owner.cid) is None


async def test_cancel_after_a_code_was_shown_ends_the_code(store_owner, real_engine):
    """The connection was started with a code no store has used yet, so Celerp Connect has no
    link to name. Cancel still asks it to disconnect, naming no link, which ends the code; the
    company's claim goes only once that is confirmed."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/codes").mock(return_value=httpx.Response(200, json={"code": CODE}))
        r = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": SHOP}, headers=_h(store_owner.tok))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/revision").mock(return_value=httpx.Response(404))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(side_effect=[
            httpx.Response(503), httpx.Response(200, json={"revoked": False, "platform": "shopify"})])
        kept = await store_owner.api.delete("/connectors/shopify/credentials", headers=_h(store_owner.tok))
        assert kept.json()["ok"] is False, kept.text
        assert await _config(real_engine, store_owner.cid) is not None
        done = await store_owner.api.delete("/connectors/shopify/credentials", headers=_h(store_owner.tok))
    assert done.json()["ok"] is True, done.text
    assert await _config(real_engine, store_owner.cid) is None
    assert gone.call_count == 2
    assert all("X-Celerp-Connector-Revision" not in c.request.headers for c in gone.calls)


@pytest.mark.parametrize("lost", [
    httpx.ReadTimeout("no answer"), httpx.RemoteProtocolError("cut off"),
    httpx.Response(503, text="busy"), httpx.Response(200, text="not json")])
async def test_a_link_whose_answer_was_lost_stays_with_the_company_that_asked(store_owner, real_engine, lost):
    """Celerp Connect may have linked the store before its answer was lost. The company that
    pasted the code keeps the connection, so no other company of the installation can take the
    store; its page comes back by itself with the first sync once the link shows."""
    other_cid, other_tok = await _other_company(real_engine, store_owner)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/redeem").mock(side_effect=[lost])
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view(SHOP)))
        mint = mock.post(f"{_relay()}/shopify/link/codes").mock(return_value=httpx.Response(200, json={"code": CODE}))
        r = await store_owner.ui.post("/settings/connectors/shopify/link", data={"code": CODE})
        assert r.status_code == 200, r.text
        assert re.search(r'hx-post="[^"]+/follow"[^>]*hx-trigger="load"', r.text), r.text
        back = await store_owner.ui.post("/settings/connectors/shopify/follow")
        taken = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": OTHER}, headers=_h(other_tok))
    assert back.headers.get("HX-Refresh") == "true"
    assert taken.status_code == 409, taken.text
    assert mint.call_count == 0
    assert await _config(real_engine, other_cid) is None
    assert await _first_state(real_engine, store_owner.cid) == "pending"


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("offline"), httpx.Response(400, json={"detail": "This code isn't valid."}),
    httpx.Response(401, json={"detail": "Invalid or expired token"})])
async def test_a_link_that_was_certainly_not_made_connects_nothing(store_owner, real_engine, answer):
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        mock.post(f"{_relay()}/shopify/link/redeem").mock(side_effect=answer if isinstance(answer, Exception) else [answer])
        r = await store_owner.api.post("/connectors/shopify/link/redeem", json={"code": CODE}, headers=_h(store_owner.tok))
    assert not r.is_success
    assert await _config(real_engine, store_owner.cid) is None


async def test_unlink_then_other_company_redeem_never_syncs_store_into_first_company(store_owner, real_engine):
    """Unlink releases the company's Shopify connection here as Disconnect does, so a store
    another company links next is never read by the first."""
    from celerp.connectors.relay_token import fetch_context

    other_cid, other_tok = await _other_company(real_engine, store_owner)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        mock.get(f"{_relay()}/tokens/shopify/revision").mock(
            side_effect=_signed_in(httpx.Response(200, json={"revision": "rev-1"})))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"ok": True})))
        u = await store_owner.api.delete("/connectors/shopify/link", headers=_h(store_owner.tok))
        assert u.status_code == 200, u.text
        assert gone.call_count == 1
        assert await _config(real_engine, store_owner.cid) is None

        r2, _ = await _redeem(store_owner.api, other_tok, mock, httpx.Response(200, json=_view(OTHER)))
        assert r2.status_code == 200, r2.text
        mock.get(f"{_relay()}/tokens/shopify/access-token").mock(
            return_value=httpx.Response(200, json={"access_token": "store-b", "store_handle": OTHER}))
        assert await fetch_context(store_owner.cid, "shopify") is None
    assert await _config(real_engine, other_cid) is not None


async def test_redeem_for_a_company_while_another_owns_shopify_spends_no_code(store_owner, real_engine):
    other_cid, other_tok = await _other_company(real_engine, store_owner)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        r2, route = await _redeem(store_owner.api, other_tok, mock, httpx.Response(200, json=_view(OTHER)))
    assert r2.status_code == 409, r2.text
    assert route.call_count == 1  # the first company's redeem only
    assert await _config(real_engine, other_cid) is None


async def test_non_owner_company_cannot_read_mint_or_unlink_shopify(store_owner, real_engine):
    """Another company's integrations manager neither learns the store nor ends its link."""
    _other_cid, other_tok = await _other_company(real_engine, store_owner)
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        r, _ = await _redeem(store_owner.api, store_owner.tok, mock, httpx.Response(200, json=_view(SHOP)))
        assert r.status_code == 200, r.text
        read = mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=_view(SHOP)))
        mint = mock.post(f"{_relay()}/shopify/link/codes").mock(return_value=httpx.Response(200, json={"code": CODE}))
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"ok": True})))
        g = await store_owner.api.get("/connectors/shopify/link", headers=_h(other_tok))
        p = await store_owner.api.post("/connectors/shopify/link/codes", json={"shop": OTHER}, headers=_h(other_tok))
        u = await store_owner.api.delete("/connectors/shopify/link", headers=_h(other_tok))
    assert (g.status_code, p.status_code, u.status_code) == (409, 409, 409), (g.text, p.text, u.text)
    assert SHOP not in g.text
    assert read.call_count == mint.call_count == gone.call_count == 0
    assert await _config(real_engine, store_owner.cid) is not None


async def test_unlink_of_a_link_no_company_owns_frees_it(store_owner):
    """A link made before companies owned it here (no company holds Shopify) is freed by Unlink."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"ok": True})))
        u = await store_owner.api.delete("/connectors/shopify/link", headers=_h(store_owner.tok))
    assert u.status_code == 200, u.text
    assert gone.call_count == 1


async def test_overview_shopify_connect_opens_the_link_panel_not_oauth():
    """The Shopify card on the connectors overview offers the link panel's Connect Shopify,
    never the retired authorization."""
    from fasthtml.common import to_xml
    from unittest.mock import AsyncMock, patch
    from ui.routes.settings_connectors import _local_connector_entry, connectors_tab_content

    entry = {**_local_connector_entry("shopify"), "ownership": "none", "local_claim": False}
    assert entry["auth_type"] == "store_link"
    with patch("ui.routes.settings_connectors._fetch_catalog", AsyncMock(return_value=([entry], None, False))), \
         patch("ui.routes.settings_connectors._get_last_runs", AsyncMock(return_value={})), \
         patch("ui.routes.settings_connectors._get_connector_config", AsyncMock(return_value=None)), \
         patch("ui.routes.settings_connectors._awaiting_reconnect", AsyncMock(return_value=[])):
        html = to_xml(await connectors_tab_content("en", token="tok", category="website", company_id="co-test"))
    assert 'hx-get="/settings/connectors/shopify/panel"' in html
    assert "oauth-redirect" not in html


async def test_shopify_authorize_is_refused_before_any_reset(store_owner, real_engine):
    """The retired Shopify authorization is refused before it touches the store's link or
    claims the connection here."""
    with respx.mock(assert_all_called=False) as mock:
        _cloud(mock)
        gone = mock.delete(f"{_relay()}/tokens/shopify").mock(
            side_effect=_signed_in(httpx.Response(200, json={"ok": True})))
        r = await store_owner.api.post("/settings/connectors/shopify/authorize-url", headers=_h(store_owner.tok))
    assert r.status_code == 409, r.text
    assert gone.call_count == 0
    assert await _config(real_engine, store_owner.cid) is None
