# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A sync refused for a reason only the company can clear answers every entry point with
the refusal itself: a person pressing Sync now (and the assistant, which calls the same
route) gets a keyed 4xx with a readable reason, never a server error; a scheduled run keeps
the refusal on the sync history as a line of text the card reads back in plain words."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from celerp.accounting_roles import catalog_refusal
from celerp.connectors.execution import ExecutionRefused
from celerp.connectors.registry import get
from celerp.connectors.relay_token import AccountShared, ConnectorUpgradeRequired, ConnectRequired, RelayUnavailable
from celerp.modules.boundary import ModuleBusy, ModuleOff
from connector_test_support import connected
from migration_support import maker, real_client, real_engine  # noqa: F401
from test_first_sync_requests import store_answers, store_owner  # noqa: F401
from test_module_off_boundary import _turn_off

pytestmark = pytest.mark.asyncio

# Each refusal, where it is raised (inside the sync, or by the execution fetching the
# store's credentials), and the status a person is answered with.
REFUSALS = {
    "module_off": ("sync", lambda: ModuleOff("celerp-docs"), 403),
    "module_busy": ("sync", lambda: ModuleBusy("celerp-docs"), 409),
    "connect_lapsed": ("sync", lambda: ConnectRequired("connectors.connect_lapsed", service="WooCommerce"), 402),
    "update_needed": ("sync", lambda: ConnectorUpgradeRequired("error.connector_update_needed", service="WooCommerce"), 426),
    "account_shared": ("context", lambda: AccountShared(
        "connectors.account_shared", service="WooCommerce",
        companies=catalog_refusal("connectors.another_company")), 409),
    "relay_unavailable": ("context", lambda: RelayUnavailable("down"), 409),
    "not_connected": ("context", None, 409),
}


async def _post_sync(owner) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {owner.tok}"}
    try:
        r = await owner.api.post("/connectors/woocommerce/sync", json={"entity": "orders"}, headers=headers)
    except Exception as exc:  # the in-process client re-raises a server error
        return 500, {"error": f"{type(exc).__name__}: {exc}"}
    return r.status_code, r.json()


async def _history(engine, cid) -> list:
    async with maker(engine)() as s:
        return (await s.execute(sa.text("SELECT errors_json FROM sync_runs WHERE company_id = :c AND entity = 'orders' AND errors_json IS NOT NULL"),
                                {"c": cid})).scalars().all()


async def test_sync_now_with_documents_off_answers_the_module_refusal(store_owner, store_answers, real_engine, monkeypatch):
    """The reach probe: Sync now for orders while the Documents module is off."""
    woo = get("woocommerce")
    await connected(store_owner.cid, woo, woo.default_directions)
    monkeypatch.setattr(woo, "_paginate", AsyncMock(side_effect=AssertionError("fetched from the store")))
    await _turn_off(store_owner.cid, "celerp-docs")
    status, body = await _post_sync(store_owner)
    assert status == 403, body
    assert body["detail"]["message_key"] == "modules.off_for_company" and body["detail"]["message"], body
    history = await _history(real_engine, store_owner.cid)
    assert history and all(isinstance(line, str) for h in history for line in json.loads(h)), history


@pytest.mark.parametrize("case", sorted(REFUSALS))
async def test_each_refusal_reaches_each_entry_point_as_its_reason(case, store_owner, store_answers, real_engine, monkeypatch):
    from celerp.connectors.sync_runner import run_connector_sync
    from ui.routes.settings_connectors import sync_failure_reason

    where, make, expected = REFUSALS[case]
    woo = get("woocommerce")
    await connected(store_owner.cid, woo, woo.default_directions)
    refuse = AsyncMock(side_effect=make() if make else None, return_value=None)
    if where == "sync":
        monkeypatch.setattr(woo, "sync_orders", refuse)
    else:
        monkeypatch.setattr("celerp.connectors.relay_token.fetch_context", refuse)

    status, body = await _post_sync(store_owner)
    assert status == expected, (status, body)
    detail = body["detail"]
    assert detail["message_key"] and detail["message"] and "{" not in detail["message"], detail

    try:
        results = await run_connector_sync(woo, store_owner.cid, purpose="schedule")
    except ExecutionRefused:
        results = []  # the scheduler catches it and leaves the connection due
    for result in results:
        assert all(isinstance(line, str) for line in result.errors or []), result.errors

    history = await _history(real_engine, store_owner.cid)
    if where == "sync" or case == "account_shared":  # a refusal the person must act on is kept
        assert history, case
    for raw in history:
        for line in json.loads(raw):
            assert isinstance(line, str), line
            reason = sync_failure_reason(line, "WooCommerce")
            assert reason and "message_key" not in reason and "{" not in reason, reason
