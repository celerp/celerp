"""Splitting an item from its own page keeps every weight and piece count typed on the form,
whatever the item is sold by."""
from __future__ import annotations

import json
import re

import pytest
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

import ui.api_client as api
from ui.api_client import APIError
from ui.i18n import t
from ui.routes.inventory import _advanced_panel

SOLD_BY = {
    # sold by: (what the lot holds, the fields its form offers)
    "meter": ({"quantity": 10, "weight": 5, "weight_unit": "kg", "pieces": 8}, {"child_weight", "child_pieces"}),
    "liter": ({"quantity": 10, "weight": 5, "weight_unit": "kg", "pieces": 8}, {"child_weight", "child_pieces"}),
    "piece": ({"quantity": 10, "weight": 5, "weight_unit": "kg"}, {"child_weight"}),
    "kg": ({"quantity": 10, "pieces": 8}, {"child_pieces"}),
}


class _Card:
    """The Split card of one item on a real company: its rendered form, and what sending it does."""

    def __init__(self, client, headers, item_id, monkeypatch):
        self.client, self.headers, self.item_id = client, headers, item_id

        async def _split(token, entity_id, payload):
            r = await client.post(f"/items/{entity_id}/split", headers=headers, json=payload)
            if r.status_code != 200:
                raise APIError(r.status_code, r.json()["detail"])
            return r.json()

        async def _get(token, entity_id):
            return await self.state(entity_id)

        monkeypatch.setattr(api, "split_item", _split)
        monkeypatch.setattr(api, "get_item", _get)

    async def state(self, item_id=None) -> dict:
        return (await self.client.get(f"/items/{item_id or self.item_id}", headers=self.headers)).json()

    async def fields(self) -> set[str]:
        """The names a child row of the rendered form sends."""
        preview = (await self.client.get(f"/items/{self.item_id}/split-preview", headers=self.headers)).json()
        html = to_xml(_advanced_panel(self.item_id, await self.state(), preview))
        assert f"/api/items/{self.item_id}/split-inline" in html
        return set(re.findall(r'name="(child_\w+)"', html))

    async def send(self, rows: dict[str, list[str]]):
        from test_ui import _authed
        from ui.app import app as ui_app
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as ui:
            ui.cookies.update(_authed())
            return await ui.post(f"/api/items/{self.item_id}/split-inline", data=rows)

    async def children(self) -> list[dict]:
        items = (await self.client.get("/items?limit=50", headers=self.headers)).json()["items"]
        return sorted((i for i in items if i["sku"] == "ROLL-1" and i.get("id") != self.item_id), key=lambda i: float(i["quantity"]))


@pytest.fixture
async def card(client, monkeypatch):
    from test_entity_files import _headers
    headers = await _headers(client)

    async def _make(sell_by: str) -> _Card:
        held = SOLD_BY[sell_by][0]
        made = await client.post("/items", headers=headers, json={
            "sku": "ROLL-1", "name": "Roll", "status": "available", "allow_splitting": True, "sell_by": sell_by, **held})
        assert made.status_code == 200, made.text
        return _Card(client, headers, made.json()["id"], monkeypatch)

    return _make


def _pieces(item: dict):
    return item.get("pieces") or (item.get("attributes") or {}).get("pieces")


@pytest.mark.parametrize("sell_by", SOLD_BY)
async def test_the_weight_and_count_typed_for_a_child_are_kept(card, sell_by):
    c = await card(sell_by)
    offered = SOLD_BY[sell_by][1]
    assert await c.fields() - {"child_qty"} == offered

    typed = {"child_qty": ["4", "1"], "child_weight": ["2", "0.5"], "child_pieces": ["3", "1"]}
    r = await c.send({k: v for k, v in typed.items() if k in offered | {"child_qty"}})

    assert r.headers.get("HX-Redirect"), r.text
    assert "HX-Trigger" not in r.headers   # nothing was left unweighed
    (small, large), mother = await c.children(), await c.state()
    assert [float(i["quantity"]) for i in (small, large, mother)] == [1, 4, 5]
    if "child_weight" in offered:
        assert [float(i["weight"]) for i in (small, large, mother)] == [0.5, 2, 2.5]
    if "child_pieces" in offered:
        assert [int(_pieces(i)) for i in (small, large, mother)] == [1, 3, 4]


@pytest.mark.parametrize("sell_by", ["meter", "liter", "piece"])
async def test_a_child_left_unweighed_is_told(card, sell_by):
    c = await card(sell_by)
    r = await c.send({"child_qty": ["4"], "child_weight": ["0.00"]})
    toast = json.loads(r.headers["HX-Trigger"])["celerpToast"]
    assert toast["message"] == t("inventory.split_rest_unweighed", "en", sku="ROLL-1")
    assert (await c.state()).get("weight") is None


async def test_each_weight_stays_with_its_own_row(card):
    """An empty row between two filled ones moves no weight to the next child."""
    c = await card("meter")
    r = await c.send({"child_qty": ["1", "", "4"], "child_weight": ["0.5", "0.00", "2"], "child_pieces": ["1", "0", "3"]})
    assert r.headers.get("HX-Redirect"), r.text
    assert [(float(i["quantity"]), float(i["weight"])) for i in await c.children()] == [(1, 0.5), (4, 2)]


@pytest.mark.parametrize("row, message", [
    ({"child_qty": ["1", ""], "child_weight": ["0.5", "2"]}, "inv.invalid_split_quantity"),
    ({"child_qty": ["1"], "child_weight": ["abc"]}, "inventory.invalid_numeric_input"),
])
async def test_a_row_that_cannot_be_read_splits_nothing_and_says_so(card, row, message):
    c = await card("meter")
    r = await c.send(row)
    assert t(message, "en") in r.text
    assert await c.children() == []
