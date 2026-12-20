# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The cost editor when a retrospective correction is refused: it says which lot or
movement blocks it and, while the lot still holds stock and the person may set costs,
offers to revalue the remaining stock only, which resends the cost with that scope."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bs4 import BeautifulSoup

import test_ui
from test_ui import _authed, ui_client  # noqa: F401  (ui_client is a fixture)
from ui import api_client as api
from ui.api_client import APIError
from ui.i18n import t

# The item and schema the table's own cost-cell tests edit.
_ITEM, _SCHEMA = test_ui.TestItemRowColumnParity._ITEM, test_ui.TestItemRowColumnParity._SCHEMA


def _refusal(remaining: bool | None) -> APIError:
    params = {"lot": "LOT-1", "movement": "LOT-1 transformed into LOT-2"}
    if remaining is not None:
        params["remaining"] = remaining
    key = "inventory.err_restate_history_held" if remaining else "inventory.err_restate_history"
    message = t(key, **params)
    return APIError(409, message, data={"message": message, "message_key": key, "params": params})


async def _edit(ui_client, patch_item, **form):
    ui_client.cookies.update(_authed())
    with (
        patch("ui.api_client.get_item_schema", new=AsyncMock(return_value=_SCHEMA)),
        patch("ui.api_client.get_item", new=AsyncMock(return_value=_ITEM.copy())),
        patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": []})),
        patch("ui.api_client.get_units", new=AsyncMock(return_value=[])),
        patch("ui.api_client.get_category_display_names", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_column_prefs", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_company", new=AsyncMock(return_value={"currency": "USD", "current_role": "owner"})),
        patch("ui.api_client.patch_item", new=patch_item),
    ):
        return await ui_client.patch("/api/items/item:1/field/cost_price_total", data={"value": "60.00", **form})


def _refused_in_cell(r) -> None:
    """The refusal stays in the cost cell, its editor open on what was typed."""
    soup = BeautifulSoup(r.text, "html.parser")
    cell = soup.find("td", class_="cell--error")
    assert cell is not None and "LOT-1" in cell.get_text(), r.text
    assert cell.find(attrs={"value": "60.00"}) is not None, r.text


def _offers(html: str) -> list:
    """Elements that resend the cost with the remaining-stock scope."""
    return [tag for tag in BeautifulSoup(html, "html.parser").find_all(True)
            if any("cost_scope" in str(v) and "remaining" in str(v) for k, v in tag.attrs.items() if k.startswith("hx-"))]


@pytest.mark.asyncio
async def test_cost_editor_offers_revaluation_on_refusal(ui_client):
    r = await _edit(ui_client, AsyncMock(side_effect=_refusal(True)))
    _refused_in_cell(r)
    assert "LOT-1 transformed into LOT-2" in r.text, r.text
    assert len(_offers(r.text)) == 1, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [False, None])
async def test_cost_editor_offers_nothing_when_no_stock_is_held(ui_client, remaining):
    """GUARD: no stock held (or none reported) means no revaluation offered."""
    r = await _edit(ui_client, AsyncMock(side_effect=_refusal(remaining)))
    _refused_in_cell(r)
    assert _offers(r.text) == [], r.text


@pytest.mark.asyncio
async def test_revaluation_resends_the_cost_with_its_scope(ui_client):
    patch_item = AsyncMock(return_value=_ITEM.copy())
    r = await _edit(ui_client, patch_item, cost_scope="remaining")
    assert r.status_code == 200, r.text
    assert patch_item.await_args.kwargs.get("cost_scope") == "remaining", patch_item.await_args


@pytest.mark.asyncio
async def test_the_api_client_sends_the_scope_only_when_given():
    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    with patch("ui.api_client._get_transport", new=lambda: httpx.MockTransport(answer)):
        await api.patch_item("tok", "item:1", {"cost_price": 12}, cost_scope="remaining")
        await api.patch_item("tok", "item:1", {"cost_price": 12})

    assert [body.get("cost_scope") for body in sent] == ["remaining", None], sent
