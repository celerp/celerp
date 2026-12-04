"""A quantity or measure typed into a document or list form is read by the one money reader
(api.typed_amount): text that is no number is refused with the form's own message and nothing is
sent; it is never read as another number, dropped, cleared or replaced by zero."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import FormData

from test_helpers import make_test_token

HOSTILE = ["12_50", "nan", "inf", "-Infinity", "1e3", "12 50", "abc"]

# door: (method, url, form with {v} for the typed text, the write, read the figure from its call)
DOORS = {
    "set available": ("post", "/docs/doc:1/set-available",
                      {"line_id": "L1", "qty[L1]": "{v}", "idempotency_key": "k-1", "binding": "b-1"},
                      "set_lines_available", lambda c: c.kwargs["quantities"]["L1"]),
    "receive return": ("post", "/docs/doc:1/receive-return",
                       {"items[0][sku]": "S1", "items[0][quantity]": "{v}"},
                       "receive_return", lambda c: c.args[2][0]["quantity"]),
    "audit count": ("post", "/lists/list:1/line/item:1", {"counted_qty": "{v}"},
                    "set_audit_count", lambda c: c.args[3]),
    "write-off quantity": ("patch", "/lists/list:1/writeoff-line/ln-1/qty_out", {"value": "{v}"},
                           "set_writeoff_line", lambda c: c.kwargs["qty_out"]),
}


async def _send(door: str, text: str):
    """The figure the door's write received, or None when the door refused the text."""
    from ui.app import app as ui_app
    method, url, form, write_name, pick = DOORS[door]
    write = AsyncMock(return_value={"count": 1, "entity_id": "doc:1"})
    with patch(f"ui.api_client.{write_name}", new=write):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await getattr(c, method)(url, data={k: v.format(v=text) for k, v in form.items()})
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
    assert await _send(door, "1,250.5") == 1250.5


@pytest.mark.asyncio
async def test_receive_return_takes_a_line_left_at_zero_as_not_back_and_passes_one_below_on():
    """A receive line left at 0 is goods that did not come back: nothing is sent for it (a box
    with nothing else says so); a figure below 0 goes on to the API's refusal."""
    assert await _send("receive return", "0") is None
    assert await _send("receive return", "-1") == -1.0


@pytest.mark.parametrize("text", HOSTILE + ["NaN", "1,5"])
def test_a_picked_line_or_lot_quantity_that_is_no_number_is_refused_naming_it(text):
    """Text money's one reader does not read as a number ("1,5" too: a comma groups thousands,
    so "1,250" is 1250 and a decimal comma is never read as another number) is refused as no
    number, naming the line and the text, never as a quantity that is merely not above 0."""
    from ui.routes.documents import _picked_quantity, _selected_line_quantities, _selected_lot_quantities

    for read in (lambda: _picked_quantity(text, "Line 1"),
                 lambda: _selected_line_quantities(FormData([("qty_0", text)])),
                 lambda: _selected_lot_quantities(FormData([("lot_0_1", "x"), ("lot_qty_0_1", text)]))):
        with pytest.raises(ValueError) as refused:
            read()
        assert str(refused.value) == f"Line 1: {text} isn't a number. Enter the quantity as a number, for example 2 or 1.5."


@pytest.mark.parametrize("text", ["", "0", "-2", "-1"])
def test_a_picked_line_or_lot_quantity_not_above_zero_is_no_pick(text):
    from ui.routes.documents import _picked_quantity, _selected_line_quantities, _selected_lot_quantities

    assert _picked_quantity(text, "Line 1") is None
    assert _selected_line_quantities(FormData([("qty_0", text)])) == [(0, None)]
    assert _selected_lot_quantities(FormData([("lot_0_1", "x"), ("lot_qty_0_1", text)])) == [(0, "lot_0_1", None)]
    assert _picked_quantity("1,250", "Line 1") == 1250 and _picked_quantity("1.5", "Line 1") == 1.5


@pytest.mark.asyncio
@pytest.mark.parametrize("text, shown", [("abc", "Line 1: abc isn't a number"), ("1,5", "Line 1: 1,5 isn't a number"),
                                         ("0", "Enter a quantity above 0 for each selected line")])
async def test_receive_goods_says_which_line_holds_no_number(text, shown):
    """The Receive Goods form answers text that is no number with the not-a-number refusal, and
    sends nothing."""
    from ui.app import app as ui_app
    write = AsyncMock(return_value={})
    with patch("ui.api_client.receive_po", new=write):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await c.post("/docs/doc:1/receive", data={"location_id": "loc:1", "qty_0": text, "line_id_0": "L1"})
    assert write.await_count == 0
    assert shown in r.headers.get("HX-Trigger", ""), r.headers


@pytest.mark.parametrize("text", HOSTILE)
def test_a_returned_weight_or_pieces_that_is_no_number_is_refused(text):
    from ui.routes.documents import _return_measures

    assert _return_measures(FormData([("weight_0", text)]), "0") == "Weight must be greater than 0."
    assert _return_measures(FormData([("weight_0", "1,250"), ("pieces_0", "3")]), "0") == {
        "weight": 1250, "pieces": 3}


@pytest.mark.parametrize("text", HOSTILE)
def test_a_reviewed_import_amount_that_is_no_number_stays_as_typed(text):
    from ui.routes.csv_import import _review_amount

    assert _review_amount(text, "USD") == text
    assert _review_amount("1,250", "USD") == "$1,250.00"
