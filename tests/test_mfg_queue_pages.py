# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Work Orders shows what each run makes, and after an action its cards and table both follow
the page's filters. Production Planning drops a production order once its runs made it all."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from html import unescape

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from celerp.events.engine import emit_event
from celerp.models.projections import Projection
from mfg_runs import complete, issue, product, receive, reopen, run, undo_receipt
from test_co_products import press, put_recipe
from test_cost_restatement import _item, _sell, _state
from test_mfg_wip_upgrade import _older_issue, _older_receive
from ui.components.operation_key import FIELD
from test_ui_mfg_operation_keys import _app, _token

pytestmark = pytest.mark.asyncio


async def _made(client, auth) -> str:
    raw = await _item(client, auth, 100.0, qty=50)
    return await product(client, auth, [(raw, 1)])


async def _ui(auth, method: str, path: str, page: str = "", **data) -> str:
    from ui.app import app as ui_app
    with _app():
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": _token(auth)})
            headers = {"HX-Request": "true", "HX-Current-URL": f"http://ui{page}"} if page else {}
            r = await c.request(method, path, headers=headers, data=data or None)
    assert r.status_code == 200, r.text
    return r.text


def _cards(html: str) -> dict[str, int]:
    return {status: int(n) for status, n in
            re.findall(r'status=(\w+)"[^>]*>.*?status-card-count">(\d+)<', html, re.S)}


async def _production_order(client, auth, item: str, qty: float) -> str:
    doc = (await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "production_order", "line_items": [{"item_id": item, "quantity": qty, "unit_price": 0}]})).json()["id"]
    r = await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return doc


async def _board(client, auth, item: str) -> dict | None:
    rows = (await client.get("/manufacturing/to-make", headers=auth["headers"])).json()["items"]
    return next((r for r in rows if r["item_id"] == item), None)


async def _make(client, auth, item: str, doc: str, key: str) -> str:
    r = await client.post("/manufacturing/to-make/make", headers=auth["headers"], json={
        "lines": [{"item_id": item, "doc_id": doc}], "idempotency_key": key})
    assert r.status_code == 200, r.text
    return r.json()["created"][0]["run_id"]


async def test_an_action_refreshes_the_cards_with_the_table(client, session, auth):
    made = await _made(client, auth)
    order = await run(client, auth, made, 3)
    html = await _ui(auth, "POST", "/manufacturing/runs/bulk/start", "/manufacturing/production",
                     selected=order, idempotency_key="start-1")
    assert re.search(r'id="mfg-status-cards"[^>]*hx-swap-oob="true"|hx-swap-oob="true"[^>]*id="mfg-status-cards"', html)
    assert (_cards(html)["planned"], _cards(html)["in_progress"]) == (0, 1)


async def test_an_action_keeps_the_page_search_and_status(client, session, auth):
    kept, other = await _made(client, auth), await _made(client, auth)
    order, hidden = await run(client, auth, kept, 3), await run(client, auth, other, 3)
    sku = (await client.get(f"/items/{kept}", headers=auth["headers"])).json()["sku"]
    html = await _ui(auth, "POST", "/manufacturing/runs/bulk/start",
                     f"/manufacturing/production?status=in_progress&q={sku}", selected=order, idempotency_key="start-2")
    assert order in html and hidden not in html


async def test_a_row_names_the_product_and_the_quantity(client, session, auth):
    made = await _made(client, auth)
    await run(client, auth, made, 7)
    item = (await client.get(f"/items/{made}", headers=auth["headers"])).json()
    row = re.search(r'<tr class="data-row">.*?</tr>', await _ui(auth, "GET", "/manufacturing/production"), re.S).group(0)
    assert f"{item['sku']} - {item['name']}" in row
    assert re.search(r'<td class="cell--number">7</td>', row)


async def test_an_empty_view_does_not_claim_nothing_was_ever_made(client, session, auth):
    assert "Nothing in production yet" in await _ui(auth, "GET", "/manufacturing/production")
    made = await _made(client, auth)
    order = await run(client, auth, made, 1)
    assert (await issue(client, auth, order)).status_code == 200
    assert (await complete(client, auth, order)).status_code == 200
    html = await _ui(auth, "GET", "/manufacturing/production")
    assert "Nothing in production yet" not in html and "No work orders match this view" in html


async def test_a_production_order_leaves_planning_once_it_is_made(client, session, auth):
    made = await _made(client, auth)
    doc = await _production_order(client, auth, made, 5)
    order = await _make(client, auth, made, doc, "make-1")
    assert (await issue(client, auth, order)).status_code == 200
    assert (await receive(client, auth, order, 2)).status_code == 200
    row = await _board(client, auth, made)
    assert (row["demand"], row["in_progress"], row["to_make"]) == (5, 3, 0)

    last = await receive(client, auth, order, 3)
    assert last.status_code == 200
    assert await _board(client, auth, made) is None

    lots = (await client.get(f"/manufacturing/{order}", headers=auth["headers"])).json()["receipts"]
    assert (await reopen(client, auth, order)).status_code == 200
    undone = await undo_receipt(client, auth, order, lots[-1]["lot_item_id"])
    assert undone.status_code == 200, undone.text
    assert (await _board(client, auth, made))["demand"] == 5


async def test_a_made_production_order_raised_later_asks_for_the_rest(client, session, auth):
    made = await _made(client, auth)
    doc = await _production_order(client, auth, made, 5)
    order = await _make(client, auth, made, doc, "make-1")
    assert (await issue(client, auth, order)).status_code == 200
    assert (await complete(client, auth, order)).status_code == 200
    assert await _board(client, auth, made) is None

    async def step(method: str, path: str = "", **body) -> None:
        version = (await client.get(f"/docs/{doc}", headers=auth["headers"])).json()["version"]
        r = await client.request(method, f"/docs/{doc}{path}", headers=auth["headers"],
                                 json={**body, "expected_version": version})
        assert r.status_code == 200, r.text

    await step("POST", "/revert-to-draft")
    await step("PATCH", fields_changed={"line_items": {"new": [{"item_id": made, "quantity": 8, "unit_price": 0}]}})
    await step("POST", "/finalize")
    row = await _board(client, auth, made)
    assert (row["on_hand"], row["to_make"], row["docs"][0]["shortfall"]) == (5, 3, 3)


async def test_goods_made_to_stock_do_not_close_a_production_order(client, session, auth):
    made = await _made(client, auth)
    await _production_order(client, auth, made, 5)
    order = await run(client, auth, made, 5)
    assert (await issue(client, auth, order)).status_code == 200
    assert (await complete(client, auth, order)).status_code == 200
    row = await _board(client, auth, made)
    assert (row["demand"], row["on_hand"], row["to_make"]) == (5, 5, 0)


async def _make_all(client, auth, lines: list[tuple[str, str]], key: str, complete: bool = True) -> dict:
    r = await client.post("/manufacturing/to-make/make", headers=auth["headers"], json={
        "lines": [{"item_id": i, "doc_id": d} for i, d in lines], "complete": complete, "idempotency_key": key})
    assert r.status_code == 200, r.text
    return r.json()


async def _runs(client, auth, item: str) -> list[dict]:
    rows = (await client.get("/manufacturing", headers=auth["headers"])).json()["items"]
    return [r for r in rows if r["output_item_id"] == item]


async def _oil_and_cake(client, auth) -> tuple[str, str, str]:
    """Oil whose recipe also makes two cake each, the cake's own recipe, and a production
    order for 10 oil and 20 cake."""
    seed, oil, cake = await press(client, auth)
    assert (await put_recipe(client, auth, cake, [(seed, 1)], None)).status_code == 200
    doc = (await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "production_order", "line_items": [
            {"item_id": oil, "quantity": 10, "unit_price": 0},
            {"item_id": cake, "quantity": 20, "unit_price": 0}]})).json()["id"]
    r = await client.post(f"/docs/{doc}/finalize", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return oil, cake, doc


@pytest.mark.parametrize("sold", [False, True])
async def test_an_order_already_made_is_skipped_not_made_for_another_order(client, session, auth, sold):
    made = await _made(client, auth)
    done = await _production_order(client, auth, made, 2)
    other = await _production_order(client, auth, made, 8)
    first = await _make_all(client, auth, [(made, done)], "planner-1")
    assert [c["quantity"] for c in first["created"]] == [2]
    if sold:
        lot = (await _runs(client, auth, made))[0]["received_lots"][0]
        await _sell(client, session, auth, lot)

    late = await _make_all(client, auth, [(made, done)], "planner-2")
    assert late["created"] == []
    assert [(s["doc_id"], s["reason"]) for s in late["skipped"]] == [(done, "nothing to make")]
    assert len(await _runs(client, auth, made)) == 1
    assert [d["doc_id"] for d in (await _board(client, auth, made))["docs"]] == [other]


async def test_an_order_already_made_with_nothing_else_open_is_skipped_as_nothing_to_make(client, session, auth):
    made = await _made(client, auth)
    done = await _production_order(client, auth, made, 2)
    await _make_all(client, auth, [(made, done)], "planner-1")
    late = await _make_all(client, auth, [(made, done)], "planner-2")
    assert (late["created"], late["skipped"][0]["reason"]) == ([], "nothing to make")


@pytest.mark.parametrize("complete", [False, True])
async def test_an_extra_made_earlier_in_the_same_action_counts_for_the_next_line(client, session, auth, complete):
    oil, cake, doc = await _oil_and_cake(client, auth)
    out = await _make_all(client, auth, [(oil, doc), (cake, doc)], "both", complete)
    assert [(c["item_id"], c["quantity"]) for c in out["created"]] == [(oil, 10)]
    assert [(s["item_id"], s["reason"]) for s in out["skipped"]] == [(cake, "nothing to make")]
    assert await _runs(client, auth, cake) == []


async def _hub_demand(client, auth, item: str) -> list[tuple[str, float]]:
    r = await client.get(f"/manufacturing/items/{item}/hub", headers=auth["headers"])
    assert r.status_code == 200, r.text
    return [(d["doc_id"], d["quantity"]) for d in r.json()["demand"]]


async def _on_board(client, auth, item: str) -> list[tuple[str, float]]:
    row = await _board(client, auth, item)
    return [(d["doc_id"], d["quantity"]) for d in row["docs"]] if row else []


async def test_an_extra_received_for_a_production_order_completes_its_line(client, session, auth):
    oil, cake, doc = await _oil_and_cake(client, auth)
    order = (await _make_all(client, auth, [(oil, doc)], "oil-only"))["created"][0]["run_id"]
    for item in (oil, cake):
        assert (await _on_board(client, auth, item), await _hub_demand(client, auth, item)) == ([], [])

    run_state = (await client.get(f"/manufacturing/{order}", headers=auth["headers"])).json()
    lot = next(r["lot_item_id"] for r in run_state["receipts"] if r.get("output_item_id") == cake)
    assert (await reopen(client, auth, order)).status_code == 200
    undone = await undo_receipt(client, auth, order, lot)
    assert undone.status_code == 200, undone.text
    assert await _on_board(client, auth, cake) == await _hub_demand(client, auth, cake) == [(doc, 20)]
    assert await _on_board(client, auth, oil) == await _hub_demand(client, auth, oil) == []


async def test_a_sold_extra_is_not_asked_for_again(client, session, auth):
    oil, cake, doc = await _oil_and_cake(client, auth)
    order = (await _make_all(client, auth, [(oil, doc)], "oil-only"))["created"][0]["run_id"]
    run_state = (await client.get(f"/manufacturing/{order}", headers=auth["headers"])).json()
    await _sell(client, session, auth, next(
        r["lot_item_id"] for r in run_state["receipts"] if r.get("output_item_id") == cake))
    assert (await _on_board(client, auth, cake), await _hub_demand(client, auth, cake)) == ([], [])


@pytest.mark.parametrize("received, asked", [((5,), 0), ((2, 3), 0), ((2,), 5)])
async def test_lots_an_older_release_received_count_for_their_production_order(
        client, session, auth, received, asked):
    raw = await _item(client, auth, 100.0, qty=50)
    made = await product(client, auth, [(raw, 1)])
    doc = await _production_order(client, auth, made, 5)
    order = await _make(client, auth, made, doc, "older")
    await _older_issue(session, auth, order, raw, 5)
    lots = [await _older_receive(session, auth, order, q) for q in received]
    await emit_event(session, company_id=auth["company_id"], entity_id=order, entity_type="mfg_order",
                     event_type="mfg.order.completed", data={}, actor_id=auth["user_id"], location_id=None,
                     source="api", idempotency_key="older-completed", metadata_={})
    await session.commit()
    await _sell(client, session, auth, *lots)
    want = [(doc, asked)] if asked else []
    assert await _on_board(client, auth, made) == await _hub_demand(client, auth, made) == want


async def _carat_allows(client, auth, decimals: int) -> None:
    units = (await client.get("/companies/me/units", headers=auth["headers"])).json()
    r = await client.put("/companies/me/units", headers=auth["headers"], json={
        "units": [{**u, "decimals": decimals} if u["name"] == "carat" else u for u in units]})
    assert r.status_code == 200, r.text


async def _carat_item(client, auth, sku: str, qty: float) -> str:
    return await _item(client, auth, 0.0 if not qty else 100.0, qty=qty, sku=sku, sell_by="carat")


@pytest.mark.parametrize("asked", [1.00004, 1.00006, 1234.56789])
async def test_a_run_is_made_for_the_exact_quantity_still_short(client, session, auth, asked):
    await _carat_allows(client, auth, 5)
    raw, made = await _carat_item(client, auth, "ROUGH", 2000), await _carat_item(client, auth, "CUT", 0)
    assert (await put_recipe(client, auth, made, [(raw, 1)], None)).status_code == 200
    doc = await _production_order(client, auth, made, asked)
    row = await _board(client, auth, made)
    assert (row["to_make"], row["docs"][0]["shortfall"]) == (asked, asked)
    assert f">{asked} carat<" in await _ui(auth, "GET", "/manufacturing")

    out = await _make_all(client, auth, [(made, doc)], "exact")
    assert [c["quantity"] for c in out["created"]] == [asked]
    order = await _state(session, auth, out["created"][0]["run_id"])
    assert (order["inputs"][0]["issued_qty"], order["receipts"][0]["quantity"]) == (asked, asked)
    assert f"{asked} x CUT" in order["description"]
    assert await _board(client, auth, made) is None


async def test_completing_with_the_prefilled_extra_receives_exactly_what_was_planned(client, session, auth):
    await _carat_allows(client, auth, 3)
    raw, made, extra = (await _carat_item(client, auth, "ROUGH", 2000), await _carat_item(client, auth, "CUT", 0),
                        await _carat_item(client, auth, "DUST", 0))
    r = await put_recipe(client, auth, made, [(raw, 1)], [{"item_id": extra, "quantity": 1, "cost_share": 10}])
    assert r.status_code == 200, r.text
    order = await run(client, auth, made, 1234.567)
    assert (await issue(client, auth, order)).status_code == 200
    page = await _ui(auth, "GET", f"/api/items/{made}/production-block")
    box = next(b for b in re.findall(r"<input[^>]*>", page) if "wo-extra-qty" in b)
    name, value = (re.search(rf' {k}="([^"]*)"', box).group(1) for k in ("name", "value"))
    assert value == "1234.567"
    await _ui(auth, "POST", f"/api/items/{made}/runs/{order}/act", action="complete",
              **{name: value, FIELD: "exact-extra"})
    receipts = (await _state(session, auth, order))["receipts"]
    assert [r["quantity"] for r in receipts] == [1234.567, 1234.567]


def _asks(html: str) -> set[str]:
    actions = json.loads(unescape(re.search(r"data-actions=(?:'([^']*)'|\"([^\"]*)\")", html).group(0).split("=", 1)[1][1:-1]))
    return {a["value"] for a in actions if a.get("confirm")}


async def test_every_action_that_moves_stock_asks_first(client, session, auth):
    assert {"issue", "return", "complete"} <= _asks(await _ui(auth, "GET", "/manufacturing/production"))
    assert {"make", "make_complete"} <= _asks(await _ui(auth, "GET", "/manufacturing"))


async def test_a_row_that_looks_unavailable_does_not_silence_the_question(client, session, auth):
    """Stock can be sold after the page was drawn, so no row tells the page to skip the question."""
    made = await _made(client, auth)
    await _make(client, auth, made, await _production_order(client, auth, made, 2), "cover-1")
    for page in ("/manufacturing", "/manufacturing/production"):
        assert "data-can" not in await _ui(auth, "GET", page)


async def _pick(auth, page: str, *selected: str) -> tuple[str, str]:
    """Make & complete from the planning page at ``page``: (the refreshed html, the message)."""
    from ui.app import app as ui_app
    with _app():
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": _token(auth)})
            r = await c.post("/manufacturing/make-selected?type=all&complete=1",
                             headers={"HX-Request": "true", "HX-Current-URL": f"http://ui{page}"},
                             data={"selected": list(selected), FIELD: "pick-1"})
    assert r.status_code == 200, r.text
    return r.text, json.loads(r.headers["HX-Trigger"])["celerpToast"]["message"]


async def test_make_selected_names_what_it_skipped_and_why(client, session, auth):
    made, other = await _made(client, auth), await _made(client, auth)
    done, short = await _production_order(client, auth, made, 2), await _production_order(client, auth, other, 3)
    await _make_all(client, auth, [(made, done)], "earlier")
    sku = (await client.get(f"/items/{made}", headers=auth["headers"])).json()["sku"]
    number = (await client.get(f"/docs/{done}", headers=auth["headers"])).json()["ref_id"]
    _, message = await _pick(auth, "/manufacturing", f"{made}|{done}", f"{other}|{short}")
    assert "completed: 1" in message and "Skipped: 1" in message
    assert f"Already covered by stock or work orders, or no longer open: {sku} ({number})" in message


async def test_make_selected_keeps_the_search_and_refreshes_the_cards(client, session, auth):
    made, other = await _made(client, auth), await _made(client, auth)
    doc, hidden = await _production_order(client, auth, made, 2), await _production_order(client, auth, other, 3)
    sku = (await client.get(f"/items/{made}", headers=auth["headers"])).json()["sku"]
    html, _ = await _pick(auth, f"/manufacturing?type=production_order&q={sku}", f"{made}|{doc}")
    assert f"{other}|{hidden}" not in html
    assert re.search(r'<div[^>]*hx-swap-oob="true"[^>]*>', html)
    counts = dict(re.findall(r'type=(\w+)"[^>]*>.*?status-card-count">(\d+)<', html, re.S))
    assert (counts["all"], counts["production_order"]) == ("1", "1")


async def test_undoing_a_receipt_names_its_quantity_and_lot(client, session, auth):
    made = await _made(client, auth)
    order = await run(client, auth, made, 6)
    assert (await issue(client, auth, order)).status_code == 200
    for qty in (2, 3):
        assert (await receive(client, auth, order, qty)).status_code == 200
    receipts = next(r for r in await _runs(client, auth, made) if r["id"] == order)["receipts"]
    html = unescape(await _ui(auth, "GET", f"/api/items/{made}/production-block"))
    for receipt in receipts:
        lot = (await client.get(f"/items/{receipt['lot_item_id']}", headers=auth["headers"])).json()
        name = f"{lot['sku']} × {receipt['quantity']:g} ({lot['barcode']})"
        option = re.search(rf'<option[^>]*value="undo:{receipt["lot_item_id"]}"[^>]*>[^<]*', html).group(0)
        assert option.count(name) == 2, option


async def test_finalizing_a_production_order_says_where_to_make_it(client, session, auth):
    from ui.app import app as ui_app
    made = await _made(client, auth)
    doc = (await client.post("/docs", headers=auth["headers"], json={
        "doc_type": "production_order", "line_items": [{"item_id": made, "quantity": 2, "unit_price": 0}]})).json()["id"]
    url = re.search(rf"/docs/{re.escape(doc)}/action/finalize[?\w=]*", await _ui(auth, "GET", f"/docs/{doc}")).group(0)
    with _app():
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": _token(auth)})
            r = await c.post(url, headers={"HX-Request": "true"})
    toast = json.loads(r.headers["HX-Trigger"])["celerpToast"]
    assert "Production Planning" in toast["message"] and toast["action"]["href"] == "/manufacturing"
    assert r.headers["HX-Redirect"] == f"/docs/{doc}"


async def test_runs_made_at_one_moment_keep_their_order(client, session, auth):
    """Runs made by one action share their time: the product page and Work Orders list them in
    the same order on every read, whichever run was worked on last."""
    made = await _made(client, auth)
    orders = [await run(client, auth, made, 1) for _ in range(4)]
    await session.execute(update(Projection).where(Projection.entity_id.in_(orders)).values(
        created_at=datetime(2026, 3, 3, tzinfo=timezone.utc)))
    await session.commit()
    for worked_on in sorted(orders):
        await issue(client, auth, worked_on)
        hub = (await client.get(f"/manufacturing/items/{made}/hub", headers=auth["headers"])).json()["runs"]
        listed = (await client.get("/manufacturing", headers=auth["headers"])).json()["items"]
        assert [r["id"] for r in hub] == [r["id"] for r in listed] == sorted(orders)
