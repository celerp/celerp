# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Agreement lists use the shared filter panel and retain their search scope."""

from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from list_kit_support import list_kit, search_field
from test_helpers import make_test_token


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "direction", "kind"), [
    ("/subscriptions", "purchasing", ""),
    ("/retainers", "sales", "retainer"),
    ("/subscribers", "sales", "subscription"),
])
async def test_agreement_list_uses_shared_filters(path, direction, kind):
    from ui.app import app

    company = {"name": "Co", "settings": {}, "current_role": "owner"}
    with (
        patch("ui.api_client.get_company", new=AsyncMock(return_value=company)),
        patch("ui.api_client.list_subscriptions", new=AsyncMock(return_value={"items": []})),
        patch("ui.api_client.subscriptions_catch_up", new=AsyncMock(return_value={"items": []})),
        patch("ui.api_client.subscriptions_summary", new=AsyncMock(return_value={})),
        patch("ui.routes.subscriptions._plans", new=AsyncMock(return_value=[])),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ui") as client:
            client.cookies.set("celerp_token", make_test_token(role="owner"))
            response = await client.get(path, params={"direction": direction, "status": "active", "review": "1"})
    assert response.status_code == 200, response.text[:300]
    _, page, panel = list_kit(response.text)
    assert panel["action"] == path
    search = search_field(panel)
    endpoint = urlsplit(search["hx-get"])
    assert endpoint.path == "/subscriptions/search"
    params = {"direction": [direction], "status": ["active"], "review": ["1"]}
    if kind:
        params["kind"] = [kind]
    assert parse_qs(endpoint.query) == params
    assert search["hx-target"] == "#sub-table"
    assert panel.select_one(".filter-reset")["href"] == f"{path}?direction={direction}"
    assert page.select_one(".page-header button[hx-get^='/subscriptions/due']") is not None
    assert page.select_one("#sub-table") is not None
