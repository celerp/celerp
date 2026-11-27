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
    # Reset must keep the persistent view filters (direction, status, review) and
    # clear only the search query and other transient filters.
    expected_reset = f"{path}?direction={direction}&status=active&review=1"
    assert panel.select_one(".filter-reset")["href"] == expected_reset, (
        f"Reset dropped status/review: {panel.select_one('.filter-reset')['href']!r}"
    )
    assert page.select_one(".page-header button[hx-get^='/subscriptions/due']") is not None
    assert page.select_one("#sub-table") is not None


@pytest.mark.asyncio
async def test_subscriptions_reset_keeps_paused_status():
    """From /subscriptions?direction=sales&status=paused&q=foo, Reset goes to
    /subscriptions?direction=sales&status=paused (not dropping status)."""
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
            response = await client.get("/subscriptions",
                                        params={"direction": "sales", "status": "paused", "q": "foo"})
    assert response.status_code == 200, response.text[:300]
    _, _page, panel = list_kit(response.text)
    reset_href = panel.select_one(".filter-reset")["href"]
    assert "status=paused" in reset_href, (
        f"Reset dropped status=paused: {reset_href!r}"
    )
    assert "q=" not in reset_href, (
        f"Reset kept the search query: {reset_href!r}"
    )


@pytest.mark.asyncio
async def test_subscriptions_reset_keeps_review_flag():
    """From /subscriptions?direction=sales&review=1, Reset goes to
    /subscriptions?direction=sales&review=1 (not dropping review)."""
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
            response = await client.get("/subscriptions",
                                        params={"direction": "sales", "review": "1"})
    assert response.status_code == 200, response.text[:300]
    _, _page, panel = list_kit(response.text)
    reset_href = panel.select_one(".filter-reset")["href"]
    assert "review=1" in reset_href, (
        f"Reset dropped review=1: {reset_href!r}"
    )
