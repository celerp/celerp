"""The item's Split card says why it cannot split: the server's refusal (nothing left,
item gone) or a one-piece item, and the Allow Splitting hint only when splitting is off."""
from __future__ import annotations

import pytest
from fasthtml.common import to_xml

import ui.api_client as api
from ui.i18n import t
from ui.routes.inventory import _advanced_panel, _item_split_preview

_ITEM = {"sku": "1000", "name": "Parcel", "quantity": 0, "sell_by": "piece",
         "allow_splitting": True, "status": "available"}


@pytest.mark.asyncio
async def test_a_refused_preview_keeps_the_server_reason(monkeypatch):
    reason = t("inventory.err_split_nothing_left")

    async def _refuse(token, entity_id, child_sku=None):
        raise api.APIError(422, reason)

    monkeypatch.setattr(api, "split_preview", _refuse)
    preview = await _item_split_preview("tok", "item:p")
    html = to_xml(_advanced_panel("item:p", _ITEM, preview))
    assert reason in html
    assert t("inv.splitting_disabled_hint") not in html


def test_a_one_piece_item_says_it_is_one_piece():
    html = to_xml(_advanced_panel("item:p", {**_ITEM, "quantity": 1}, {"cannot_split": True}))
    assert t("inventory.cannot_split_one_piece") in html
    assert t("inv.splitting_disabled_hint") not in html


def test_the_allow_splitting_hint_shows_only_when_splitting_is_off():
    html = to_xml(_advanced_panel("item:p", {**_ITEM, "allow_splitting": False}, {"cannot_split": True}))
    assert t("inv.splitting_disabled_hint") in html


@pytest.mark.asyncio
async def test_the_bulk_split_says_splitting_is_off_instead_of_offering_the_form(client, monkeypatch):
    from test_entity_files import _headers
    from ui.app import app as ui_app
    from httpx import ASGITransport, AsyncClient
    from test_ui import _authed

    headers = await _headers(client)
    made = await client.post("/items", headers=headers, json={
        "sku": "WHOLE-1", "name": "Whole lot", "status": "available", "sell_by": "piece",
        "quantity": 10, "allow_splitting": False})
    assert made.status_code == 200, made.text
    preview = (await client.get(f"/items/{made.json()['id']}/split-preview", headers=headers)).json()
    assert preview["cannot_split"] is True

    async def _preview(token, entity_id, child_sku=None):
        return preview

    monkeypatch.setattr(api, "split_preview", _preview)
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as ui:
        ui.cookies.update(_authed())
        html = (await ui.get(f"/api/items/bulk/split-preview?entity_id={made.json()['id']}")).text
    assert t("inventory.err_allow_splitting_set_no_item_change") in html
    assert "split-preview-table" not in html


def test_thai_names_the_type_number_inventory_and_paid_columns():
    assert [t(key, "th") for key in ("th.type", "th.number", "nav.inventory", "label.paid")] == [
        "ประเภท", "เลขที่",
        "สินค้าคงคลัง",
        t("enum.doc_status.paid", "th")]
