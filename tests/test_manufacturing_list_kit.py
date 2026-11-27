# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Manufacturing lists keep their live-search endpoints and bulk toolbars on the shared kit."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from list_kit_support import list_kit, search_field
from test_helpers import make_test_token


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "params", "endpoint", "reset"), [
    ("/manufacturing", {"type": "invoice"}, "/manufacturing/to-make-search?type=invoice",
     "/manufacturing?type=invoice"),
    ("/manufacturing/production", {"status": "completed"}, "/manufacturing/search?status=completed",
     "/manufacturing/production?status=completed"),
])
async def test_manufacturing_list_uses_shared_filters(path, params, endpoint, reset):
    from ui.app import app

    company = {"name": "Co", "settings": {}, "current_role": "owner", "timezone": "UTC"}
    with (
        patch("ui.api_client.get_company", new=AsyncMock(return_value=company)),
        patch("ui.api_client.manufacturing_to_make", new=AsyncMock(return_value={"items": []})),
        patch("ui.api_client.list_mfg_orders", new=AsyncMock(return_value={"items": []})),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ui") as client:
            client.cookies.set("celerp_token", make_test_token(role="owner"))
            response = await client.get(path, params=params)
            fragment = await client.get(endpoint + "&q=Sample")
            assert fragment.headers.get("HX-Push-Url") == reset + "&q=Sample"
    assert response.status_code == 200, response.text[:300]
    _, page, panel = list_kit(response.text)
    assert panel["action"] == path
    search = search_field(panel)
    assert search["hx-get"] == endpoint
    assert search["hx-target"] == "#mfg-table"
    assert panel.select_one(".filter-reset")["href"] == reset
    assert page.select_one(".table-scroll-wrap #mfg-table") is not None
