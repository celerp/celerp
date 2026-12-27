"""A quantity or measure typed into an inventory form is read by the one money reader
(api.typed_amount): text that is no number is refused with the form's own message and nothing is
sent; it is never read as another number, dropped or replaced by zero."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token

HOSTILE = ["12_50", "nan", "inf", "-Infinity", "1e3", "12 50", "abc"]
_ITEM = {"entity_id": "item:1", "sku": "S1", "quantity": 5000, "sell_by": "piece"}

# door: (url, form with {v} for the typed text, the write, read the figure from its call)
DOORS = {
    "reserve": ("/api/items/item:1/reserve", {"quantity": "{v}"}, "reserve_item", lambda c: c.args[2]),
    "unreserve": ("/api/items/item:1/unreserve", {"quantity": "{v}"}, "unreserve_item", lambda c: c.args[2]),
    "return to vendor": ("/api/items/item:1/return-to-vendor", {"quantity": "{v}"},
                         "return_item_to_vendor", lambda c: c.args[2]),
    "bring back in": ("/api/items/item:1/bring-back-in", {"quantity": "{v}"}, "adjust_item",
                      lambda c: c.args[2] - 5000),
    "split parts": ("/api/items/item:1/split", {"parts": "{v}"}, "split_item",
                    lambda c: c.args[2]["children"][0]["quantity"]),
    "split inline": ("/api/items/item:1/split-inline", {"child_qty": "{v}"}, "split_item",
                     lambda c: c.args[2]["children"][0]["quantity"]),
    "split inline weight": ("/api/items/item:1/split-inline", {"child_qty": "1", "child_weight": "{v}"},
                            "split_item", lambda c: c.args[2]["children"][0]["weight"]),
    "split inline mother": ("/api/items/item:1/split-inline", {"child_qty": "1", "mother_qty": "{v}"},
                            "split_item", lambda c: c.args[2]["mother_qty"]),
    "batch split": ("/api/items/item:1/batch-split", {"batch_qty": "{v}", "batch_count": "2"}, "split_item",
                    lambda c: c.args[2]["children"][0]["quantity"]),
    "batch complement": ("/api/items/item:1/batch-split",
                         {"batch_qty": "1", "batch_count": "2", "batch_complement": "{v}"}, "split_item",
                         lambda c: c.args[2]["children"][0]["weight"]),
    "bulk split": ("/api/items/bulk/split", {"entity_id": "item:1", "child_qty": "{v}"}, "split_item",
                   lambda c: c.args[2]["children"][0]["quantity"]),
    "bulk split weight": ("/api/items/bulk/split", {"entity_id": "item:1", "child_qty": "1", "child_weight": "{v}"},
                          "split_item", lambda c: c.args[2]["children"][0]["weight"]),
    "bulk transform": ("/api/items/bulk/transform", {"entity_id": "item:1", "child_qty": "{v}"}, "transform_item",
                       lambda c: c.args[2]["child_quantity"]),
    "bulk transform weight": ("/api/items/bulk/transform",
                              {"entity_id": "item:1", "child_qty": "1", "child_weight": "{v}"}, "transform_item",
                              lambda c: c.args[2]["child_weight"]),
}


async def _send(door: str, text: str):
    """The figure the door's write received, or None when the door refused the text."""
    from ui.app import app as ui_app
    url, form, write_name, pick = DOORS[door]
    write = AsyncMock(return_value={"entity_id": "item:2"})
    mocks = {"get_item": AsyncMock(return_value=dict(_ITEM)), "set_item_status": AsyncMock(),
             "get_company": AsyncMock(return_value={"settings": {}}), write_name: write}
    with patch.multiple("ui.api_client", **mocks):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.post(url, data={k: v.format(v=text) for k, v in form.items()})
    assert r.status_code < 500, r.text
    return pick(write.call_args) if write.await_count else None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
@pytest.mark.parametrize("text", HOSTILE)
async def test_a_typed_quantity_that_is_no_number_is_refused_and_nothing_is_sent(door, text):
    assert await _send(door, text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
async def test_a_typed_quantity_is_read_as_written(door):
    assert await _send(door, "2.5") == 2.5


def test_an_extra_on_complete_that_is_no_number_is_named_never_sent():
    from starlette.datastructures import FormData

    from ui.routes.inventory import _extras_entered
    for text in HOSTILE + [""]:
        assert _extras_entered(FormData([("also:item:9", text)])) == ([], ("item:9", False))
    assert _extras_entered(FormData([("also:item:9", "1,250")]))[0] == [{"item_id": "item:9", "quantity": 1250}]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", HOSTILE + ["2.5", "-3"])
async def test_a_batch_count_that_is_no_whole_number_is_refused_never_misread(text):
    DOORS["batch count"] = ("/api/items/item:1/batch-split", {"batch_qty": "1", "batch_count": "{v}"},
                            "split_item", lambda c: len(c.args[2]["children"]))
    try:
        assert await _send("batch count", text) is None
        assert await _send("batch count", "3") == 3
    finally:
        del DOORS["batch count"]


@pytest.mark.asyncio
async def test_a_split_pieces_complement_is_sent_as_typed_for_the_server_to_judge():
    # The item-detail split once sent int(round(2.5)) = 2 pieces; it now sends what was typed, as the
    # bulk split does, and the server's one pieces reader refuses a count that is not whole.
    DOORS["split complement"] = ("/api/items/item:1/split-inline", {"child_qty": "1", "child_pieces": "{v}"},
                                 "split_item", lambda c: c.args[2]["children"][0]["attributes"]["pieces"])
    _ITEM["sell_by"] = "carat"
    try:
        assert await _send("split complement", "2.5") == 2.5
        assert await _send("split complement", "abc") is None
    finally:
        del DOORS["split complement"]
        _ITEM["sell_by"] = "piece"
