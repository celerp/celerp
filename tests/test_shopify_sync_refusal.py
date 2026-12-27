# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""What the desktop makes of each answer Celerp Connect gives for a linked Shopify
store's token, on the two surfaces a merchant meets it: a sync's execution refusal and
the Shopify panel's linked state. A store Connect does not sync yet (its plan, or the
Connect scopes) is told why and what to do, never that it is not connected; the relay's
refusals are read by their code, never by their English."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_owner  # noqa: F401 - fixture
from test_shopify_panel import link_signed_in  # noqa: F401 - fixture
from ui.i18n import t

SHOP = "review-store.myshopify.com"
RELAY = "http://relay.test"
PLAN_WORDS = "Approve the Inventory Sync plan in Low Stock Reorder to start syncing this store"
SCOPES_WORDS = "Allow Connect to sync your store"
PLAN = {"code": "plan_needed", "message": PLAN_WORDS}
SCOPES = {"code": "scopes_needed", "message": SCOPES_WORDS}
REINSTALL = {"code": "reinstall_needed",
             "message": "Install Low Stock Reorder again from the Shopify App Store to sync this store"}
MOVED = {"code": "plan_moved", "message": ("The plan moved to the Celerp that signed in to your account. "
                                          "Sync from that Celerp, or sign in to your account here")}
NEWER_WORDS = "A reason this Celerp does not know yet"
NEWER = {"code": "a_newer_reason", "message": NEWER_WORDS}
# Every key the desktop tells a linked store that does not sync.
REFUSAL_KEYS = ("connectors.shopify_plan_needed", "connectors.shopify_scopes_needed",
                "connectors.shopify_reinstall_needed", "connectors.shopify_plan_moved")

# Relay answer -> (ExecutionRefused reason, or None for a context; the message key the
# merchant is told; its params). Each expectation is written from what the merchant
# must do, not from the code under test.
EXECUTION_TABLE = {
    "linked_and_allowed": (httpx.Response(200, json={"access_token": "shpat_x", "store_handle": SHOP}),
                           None, None, {}),
    "no_link": (httpx.Response(404, json={"detail": "No shopify connection found"}),
                "not_connected", "connectors.fail_not_connected", {}),
    "plan_needed": (httpx.Response(403, json={"detail": PLAN}),
                    "store_sync_refused", "connectors.shopify_plan_needed", {}),
    "scopes_needed": (httpx.Response(403, json={"detail": SCOPES}),
                      "store_sync_refused", "connectors.shopify_scopes_needed", {}),
    "reinstall_needed": (httpx.Response(403, json={"detail": REINSTALL}),
                         "store_sync_refused", "connectors.shopify_reinstall_needed", {}),
    "plan_moved": (httpx.Response(403, json={"detail": MOVED}),
                   "store_sync_refused", "connectors.shopify_plan_moved", {}),
    "unknown_code_with_words": (httpx.Response(403, json={"detail": NEWER}),
                                "store_sync_refused", "error.cloud_said", {"reason": NEWER_WORDS}),
    "refusal_without_words": (httpx.Response(403, json={"detail": {"code": "a_newer_reason"}}),
                              "not_connected", "connectors.fail_not_connected", {}),
    "refusal_words_without_code": (httpx.Response(403, json={"detail": PLAN_WORDS}),
                                   "store_sync_refused", "error.cloud_said", {"reason": PLAN_WORDS}),
    "open_from_admin": (httpx.Response(409, json={"detail": "Open the app from Shopify Admin"}),
                        "store_sync_refused", "connectors.shopify_reconnect", {}),
    "server_error": (httpx.Response(503, json={"detail": "Shopify is busy. Try again in a minute."}),
                     "relay_unavailable", None, {}),
    "unreachable": (httpx.ConnectError("refused"), "relay_unavailable", None, {}),
}


@pytest.fixture
def owned_shopify(monkeypatch):
    monkeypatch.setattr("celerp.gateway.state.relay_http_url", lambda: RELAY)
    monkeypatch.setattr("celerp.gateway.state.relay_session_headers", lambda: {"X-Session-Token": "test-session-token"})
    monkeypatch.setattr("celerp.gateway.state.get_session_token", lambda: "session")
    monkeypatch.setattr("celerp.connectors.ownership.connector_owned_by_company", AsyncMock(return_value=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(EXECUTION_TABLE))
async def test_sync_execution_reads_each_relay_answer(case, owned_shopify):
    from celerp.connectors.execution import REFUSALS, ExecutionRefused, _credentials, execution_refusal

    answer, reason, key, params = EXECUTION_TABLE[case]
    ex = SimpleNamespace(company_id="00000000-0000-0000-0000-000000000001", connector="shopify")
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(f"{RELAY}/tokens/shopify/access-token")
        route.mock(side_effect=answer) if isinstance(answer, Exception) else route.mock(return_value=answer)
        if reason is None:
            ctx = await _credentials(ex)
            assert ctx.access_token == "shpat_x" and ctx.store_handle == SHOP
            return
        with pytest.raises(ExecutionRefused) as refused:
            await _credentials(ex)
    assert refused.value.reason == reason
    told = execution_refusal(refused.value, "shopify")
    if key is not None:
        assert told["message_key"] == key
        assert {k: told["params"].get(k) for k in params} == params
    if reason == "store_sync_refused":
        # Only the merchant can clear it, so the work waits for them, and it is never
        # read as a missing connection.
        assert REFUSALS[reason] == "park"
        assert told["message_key"] != "connectors.fail_not_connected"


def test_plan_and_scopes_words_name_the_next_step():
    plan = t("connectors.shopify_plan_needed", "en")
    assert "Inventory Sync" in plan and "Low Stock Reorder" in plan and "Connect + AI" in plan
    assert "Remote Access" not in plan
    scopes = t("connectors.shopify_scopes_needed", "en")
    assert "allow Connect" in scopes and "Remote Access" not in scopes
    reinstall = t("connectors.shopify_reinstall_needed", "en")
    assert "Install it again from the Shopify App Store" in reinstall
    moved = t("connectors.shopify_plan_moved", "en")
    assert moved.startswith("The plan moved to the Celerp that signed in to your account")
    assert "sign in" in moved


def _relay() -> str:
    from celerp.gateway.state import relay_http_url
    return relay_http_url()


# The panel's linked state -> the words it shows above the store (None: none of them).
PANEL_TABLE = {
    "allowed": (None, None),
    "plan_needed": (PLAN, "connectors.shopify_plan_needed"),
    "scopes_needed": (SCOPES, "connectors.shopify_scopes_needed"),
    "reinstall_needed": (REINSTALL, "connectors.shopify_reinstall_needed"),
    "plan_moved": (MOVED, "connectors.shopify_plan_moved"),
    "unknown_code_with_words": (NEWER, "error.cloud_said"),
    "no_words": ({"code": "a_newer_reason"}, None),
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("link_signed_in")
@pytest.mark.parametrize("case", sorted(PANEL_TABLE))
async def test_panel_linked_state_tells_why_the_store_does_not_sync(case, store_owner):
    refused, key = PANEL_TABLE[case]
    view = {"shop": SHOP, "instance_id": None, "scopes": ["read_products"], "sync_refused": refused}
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{_relay()}/shopify/link").mock(return_value=httpx.Response(200, json=view))
        page = await store_owner.ui.get("/settings/connectors/shopify")
    assert page.status_code == 200, page.text
    assert SHOP in page.text
    for each in REFUSAL_KEYS:
        assert (t(each, "en") in page.text) == (each == key), (case, each)
    assert (NEWER_WORDS in page.text) == (key == "error.cloud_said"), case
