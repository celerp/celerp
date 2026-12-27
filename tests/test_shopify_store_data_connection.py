# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Shopify's privacy requests reach a Celerp only over its relay connection. A Celerp that
holds a Shopify store's data (a connection to one, or contacts imported from one) opens that
connection and keeps it, whatever its plan, until the data is gone. Without such data a Celerp
with no Connect address connects only for a live share, as before."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa

from connector_test_support import connected  # noqa: F401 - fixture
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_main import _offline_lifespan
from test_shopify_compliance_delivery import CUSTOMER, SHOP, _deliver, relay_links  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("connector_modules_running", "signed_in_to_cloud")]

IID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def free(monkeypatch):
    """A Celerp whose plan ended: it still has its credential, and a Connect address the
    next entitlement answer takes away. The relay socket itself is not opened."""
    import celerp.gateway.client as gw
    from celerp.config import settings
    for name, value in {"gateway_token": "k", "gateway_instance_id": IID, "cloud_disconnected": False,
                        "celerp_public_url": "https://was-paid.celerp.com", "backup_enabled": False}.items():
        monkeypatch.setattr(settings, name, value)

    async def run(self):
        self._relay_status = "active"
    monkeypatch.setattr(gw.GatewayClient, "run", run)
    gw.set_client(None)
    yield settings
    gw.set_client(None)


async def _connection_only(owner) -> None:
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig
    async with get_session_ctx() as s:
        s.add(ConnectorConfig(company_id=owner.cid, connector="shopify"))
        await s.commit()


async def _contacts_only(owner) -> None:
    """The state an uninstall and a disconnect leave: imported contacts, no connection."""
    from celerp.connectors import upsert
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig
    await upsert.upsert_contact_from_shopify(owner.cid, CUSTOMER, store=SHOP)
    async with get_session_ctx() as s:
        await s.execute(sa.delete(ConnectorConfig))
        await s.commit()


async def _nothing(owner) -> None:
    from celerp.db import get_session_ctx
    from celerp.models.connector_config import ConnectorConfig
    async with get_session_ctx() as s:
        await s.execute(sa.delete(ConnectorConfig))
        await s.commit()


HOLDS = pytest.mark.parametrize("holds", [_connection_only, _contacts_only])


async def _entitlement_answer(**kwargs) -> None:
    from celerp.services.cloud_entitlement import apply_activation_state
    with patch("celerp.config.record_cloud_activation", return_value=True):
        assert await apply_activation_state("k", IID, public_url=None, tier="free", status="active", **kwargs)


async def _boot_connects(free) -> bool:
    from celerp.gateway.client import get_client
    from celerp.main import lifespan
    free.celerp_public_url = ""
    with _offline_lifespan():
        async with lifespan(MagicMock()):
            return get_client() is not None


async def _reaped(free) -> bool:
    from celerp.gateway.client import GatewayClient
    free.celerp_public_url = ""
    return await GatewayClient("k", IID, "wss://relay.test")._should_reap()


@HOLDS
async def test_the_entitlement_answer_connects_a_celerp_holding_a_stores_data(store_owner, free, holds):
    from celerp.gateway.client import get_client
    await holds(store_owner)
    await _entitlement_answer()
    assert free.celerp_public_url == "", "the plan ended: no Connect address, so no remote access"
    assert get_client() is not None


@HOLDS
async def test_a_start_connects_a_celerp_holding_a_stores_data(store_owner, free, holds):
    await holds(store_owner)
    assert await _boot_connects(free)


@HOLDS
async def test_the_connection_is_kept_while_the_data_is_held(store_owner, free, holds):
    await holds(store_owner)
    assert not await _reaped(free)


async def test_without_a_stores_data_nothing_connects(store_owner, free):
    from celerp.gateway.client import get_client
    await _nothing(store_owner)
    await _entitlement_answer()
    assert get_client() is None
    assert not await _boot_connects(free)
    assert await _reaped(free)


@pytest.mark.parametrize("topic", ["shop/redact", "customers/redact"])
async def test_the_connection_may_end_once_the_erasure_is_done(store_owner, free, relay_links, topic):
    """The erased contact stays in the books under its import key and counts no more."""
    relay_links(None)
    await _contacts_only(store_owner)
    assert not await _reaped(free)
    assert await _deliver(topic, {"customer": {"id": CUSTOMER["id"]}} if topic == "customers/redact" else {})
    assert await _reaped(free)


async def test_a_shop_erasure_that_removes_the_connection_ends_the_need_for_one(store_owner, free, relay_links):
    relay_links(None)
    await _connection_only(store_owner)
    assert await _deliver("shop/redact", {})
    assert await _reaped(free)


async def test_any_one_personal_field_left_is_data_held(store_owner):
    """A contact counts for each field an erasure clears, and an import with none does not."""
    from celerp.connectors import upsert
    from celerp.connectors.shopify_compliance import holds_store_data
    await _nothing(store_owner)
    await upsert.upsert_contact_from_shopify(store_owner.cid, {"id": 1}, store=SHOP)
    assert not await holds_store_data()
    for n, field in enumerate(({"first_name": "Ada"}, {"email": "a@example.com"}, {"phone": "+15550100"},
                               {"addresses": [{"city": "Springfield"}]},
                               {"addresses": [{"country": "United States"}]}), start=2):
        await upsert.upsert_contact_from_shopify(store_owner.cid, {"id": n, **field}, store=SHOP)
        assert await holds_store_data(), field
        await upsert.redact_shopify_customer(store_owner.cid, n)
        assert not await holds_store_data(), field


async def test_a_disconnect_or_a_missing_credential_still_holds_the_connection_down(store_owner, free):
    from celerp.gateway.client import get_client
    await _contacts_only(store_owner)
    free.cloud_disconnected = True
    assert not await _boot_connects(free)
    free.cloud_disconnected = False
    free.gateway_token = ""
    assert not await _boot_connects(free)
    assert get_client() is None


async def test_a_failed_lookup_behaves_at_each_gate_as_a_failed_share_lookup(store_owner, free):
    from celerp.gateway.client import get_client
    broken = AsyncMock(side_effect=RuntimeError("lookup failed"))
    with patch("celerp.connectors.shopify_compliance.holds_store_data", broken):
        await _entitlement_answer()
        assert get_client() is None
        assert not await _reaped(free), "an unknown answer defers the teardown"
        with pytest.raises(RuntimeError, match="lookup failed"):
            await _boot_connects(free)


async def test_the_connection_gives_no_paid_feature(store_owner, free):
    """The connection a store's data opens is the one a live share opens: the same client,
    built from the same settings, with no Connect address and no paid session."""
    from celerp.gateway.client import get_client
    from celerp.gateway.state import relay_session_headers

    async def opened() -> dict:
        await _entitlement_answer()
        client = get_client()
        assert not free.celerp_public_url
        return {"hello": client._build_hello_payload("", ""),
                "paid_session": relay_session_headers().get("X-Session-Token", "")}

    from celerp.gateway import client as gw
    await _nothing(store_owner)
    with patch("celerp.gateway.has_active_share", AsyncMock(return_value=True)):
        shared = await opened()
    gw.set_client(None)
    await _contacts_only(store_owner)
    assert await opened() == shared
