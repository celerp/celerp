# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A relay connection with nothing to serve lets go by itself, and the same running Celerp
opens a new one the next time it needs it: a document shared again, a plan bought again. The
real run loop and its idle check run here, against a relay on this computer."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import websockets
from websockets.asyncio.client import ClientConnection

from connector_test_support import connected  # noqa: F401 - fixture
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_shopify_compliance_delivery import _deliver, relay_links  # noqa: F401
from test_shopify_store_data_connection import _contacts_only

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running", "signed_in_to_cloud")]

IID = "11111111-1111-1111-1111-111111111111"
IDLE_CHECK = 0.3


async def _until(holds, what: str) -> None:
    for _ in range(200):
        if holds():
            return
        await asyncio.sleep(0.05)
    pytest.fail(f"never happened: {what}")


@pytest.fixture
async def relay(monkeypatch):
    """A relay that answers each hello, for a Celerp with a credential and no Connect
    address. ``open`` counts the connections up now, ``most`` the most there were at once;
    a connection attempt waits for ``admits``."""
    from celerp.config import settings
    from celerp.gateway import client as gw, shutdown
    for name, value in {"gateway_token": "k", "gateway_instance_id": IID, "cloud_disconnected": False,
                        "celerp_public_url": "", "backup_enabled": False}.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(gw, "_REAP_INTERVAL", IDLE_CHECK)
    relay = SimpleNamespace(hellos=0, open=0, most=0, attempts=0, paid=False, admits=asyncio.Event())
    relay.admits.set()

    async def admit(_connection, _request):
        relay.attempts += 1
        await relay.admits.wait()

    async def serve(ws):
        relay.open += 1
        relay.most = max(relay.most, relay.open)
        try:
            await ws.recv()
            relay.hellos += 1
            await ws.send(json.dumps({"type": "hello_ack", "payload": {
                "session_token": "paid-session" if relay.paid else "", "instance_id": IID, "feature_flags": {},
                "tier": "cloud" if relay.paid else "free", "status": "active"}}))
            async for _ in ws:
                pass
        except websockets.ConnectionClosed:
            pass
        finally:
            relay.open -= 1

    connect = websockets.connect
    gw.set_client(None)
    async with websockets.serve(serve, "127.0.0.1", 0, process_request=admit) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(gw.websockets, "connect",
                            lambda _url, **kw: connect(f"ws://127.0.0.1:{port}", **{**kw, "ssl": None}))
        yield relay
        relay.admits.set()
        await shutdown()
        gw.set_client(None)


@pytest.fixture
def needed(monkeypatch):
    """Whether something needs the connection, set by the test."""
    import celerp.gateway as gateway
    need = SimpleNamespace(now=True)

    async def needs_connection() -> bool:
        return need.now
    monkeypatch.setattr(gateway, "needs_connection", needs_connection)
    return need


def _client():
    from celerp.gateway.client import get_client
    return get_client()


def _active() -> bool:
    return _client() is not None and _client().relay_status == "active"


def _session() -> str:
    """The session token held now, past the signed-in fixture's stand-in for reading it."""
    from celerp.gateway import state
    return state._session_token


async def _let_go() -> None:
    await _until(lambda: _client() is None, "the idle connection let go")


async def test_a_document_shared_again_is_served(store_owner, relay, monkeypatch):
    from celerp.services import relay_share

    async def address(token):
        return f"https://share.example/{token}"
    monkeypatch.setattr(relay_share, "mint_free_share_url", address)
    api, headers = store_owner.api, {"Authorization": f"Bearer {store_owner.tok}"}
    made = await api.post("/docs", headers=headers, json={
        "doc_type": "invoice", "total": 5.0,
        "line_items": [{"description": "W", "quantity": 1, "unit_price": 5.0}]})
    share = f"/docs/{made.json()['id']}/share"

    assert (await api.post(share, headers=headers)).json()["active"]
    await _until(_active, "the first share connected")
    first = _client()
    await asyncio.sleep(IDLE_CHECK * 3)
    assert _client() is first and relay.open == 1, "kept while the link is live"

    assert (await api.delete(share, headers=headers)).status_code == 200
    await _let_go()
    assert (await api.post(share, headers=headers)).json()["active"]
    await _until(_active, "the second share connected")
    assert relay.hellos == 2 and relay.most == 1


async def test_a_plan_bought_again_connects(store_owner, relay, relay_links):
    from celerp.services.cloud_entitlement import apply_activation_state

    async def answer(address: str, tier: str) -> None:
        with patch("celerp.config.record_cloud_activation", return_value=True):
            await apply_activation_state("k", IID, public_url=address, tier=tier, status="active")

    relay_links(None)
    await _contacts_only(store_owner)
    await answer("", "free")
    await _until(_active, "a store's data connected")
    assert await _deliver("shop/redact", {})
    await _let_go()
    relay.paid = True
    await answer("https://paid.celerp.com", "cloud")
    await _until(_active, "the plan bought again connected")
    assert _session() == "paid-session" and relay.hellos == 2 and relay.most == 1


async def test_a_connection_needed_while_the_old_one_closes_follows_it(relay, needed, monkeypatch):
    """The old connection's end neither cancels the new client nor clears its session, and
    the relay never sees two connections of one installation."""
    from celerp.gateway import ensure_running
    may_close, close = asyncio.Event(), ClientConnection.close

    async def slow_close(self, *args, **kwargs):
        await may_close.wait()
        await close(self, *args, **kwargs)

    ensure_running()
    await _until(_active, "connected")
    monkeypatch.setattr(ClientConnection, "close", slow_close)
    needed.now = False
    await _let_go()
    needed.now = relay.paid = True
    ensure_running()
    new = _client()
    ensure_running()
    assert _client() is new, "one client at a time"
    await asyncio.sleep(0.2)
    assert relay.open == 1 and relay.hellos == 1, "the new connection waits for the old one's end"
    may_close.set()
    await _until(_active, "the new client connected")
    await asyncio.sleep(IDLE_CHECK * 2)
    assert _client() is new and new.relay_status == "active"
    assert _session() == "paid-session"
    assert relay.hellos == 2 and relay.most == 1


async def test_a_connection_let_go_while_still_connecting_does_not_stay(relay, needed):
    from celerp.gateway import ensure_running
    relay.admits.clear()
    needed.now = False
    ensure_running()
    await _until(lambda: relay.attempts == 1, "connecting")
    await _let_go()
    needed.now = True
    ensure_running()
    relay.admits.set()
    await _until(_active, "the new client connected")
    assert relay.hellos == 1 and relay.open == 1, "only the new client is served"


async def test_a_stop_while_the_old_connection_closes_leaves_nothing_running(relay, needed, monkeypatch):
    from celerp.gateway import ensure_running, shutdown
    may_close, close = asyncio.Event(), ClientConnection.close

    async def slow_close(self, *args, **kwargs):
        await may_close.wait()
        await close(self, *args, **kwargs)

    ensure_running()
    await _until(_active, "connected")
    monkeypatch.setattr(ClientConnection, "close", slow_close)
    needed.now = False
    await _let_go()
    ensure_running()
    assert await shutdown()
    may_close.set()
    await _until(lambda: relay.open == 0, "the old connection closed")
    await asyncio.sleep(0.2)
    assert _client() is None and relay.hellos == 1


async def test_a_disconnected_celerp_stays_down_after_letting_go(relay, needed, monkeypatch):
    from celerp.config import settings
    from celerp.gateway import ensure_running
    ensure_running()
    await _until(_active, "connected")
    needed.now = False
    await _let_go()
    monkeypatch.setattr(settings, "cloud_disconnected", True)
    needed.now = True
    ensure_running()
    await asyncio.sleep(0.2)
    assert _client() is None and relay.open == 0 and relay.hellos == 1
