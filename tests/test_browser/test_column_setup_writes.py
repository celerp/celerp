# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: the column setup a page saves lands in the order the user made the changes.
A change, a reset and the move of an older browser copy all go through one queue per page, so
an earlier answer that arrives late, or a request whose answer is lost on the way, never puts
back a setup the user has since changed or reset. The browser copy is cleared part by part,
only for the parts the server kept."""
from __future__ import annotations

import uuid

import pytest

from playwright.sync_api import expect

from .conftest import htmx_idle, saved_column_layout

pytestmark = pytest.mark.browser

_PREFS = "**/column-prefs**"  # a change and the move of a browser copy (/column-prefs/keep-saved)


@pytest.fixture
def inventory_key(page, ui_server, api):
    api.post("/items", json={"sku": f"CQ-{uuid.uuid4().hex[:8]}", "name": "Queue Item",
                             "quantity": 1, "sell_by": "piece"}).raise_for_status()
    page.goto(f"{ui_server}/inventory", wait_until="load")
    page.wait_for_selector("#data-table thead th[data-key]", state="attached", timeout=10000)
    htmx_idle(page)
    return page.locator("#data-table thead th[data-key]").first.get_attribute("data-key")


def _deliver(route, drop=False):
    """Send a held request on to the server; its answer reaches the page unless ``drop``."""
    answer = route.fetch()
    route.abort() if drop else route.fulfill(response=answer)


def _held_until(page, held, n):
    page.wait_for_timeout(300)  # let the page send what it is going to send
    assert len(held) == n, f"{len(held)} column setup requests were in flight at once, expected {n}"


def _release_newest_first(page, held, total, drop_first=False):
    """Answer the held requests newest first, as a slow network can, until ``total`` have been
    answered. A request the queue sends only after an earlier answer is held and answered too."""
    done = 0
    while done < total:
        page.wait_for_timeout(200)
        assert held, f"only {done} of {total} column setup requests were sent"
        route = held.pop()
        _deliver(route, drop=drop_first and done == 0)
        done += 1


def test_an_earlier_save_answered_late_does_not_overwrite_a_newer_one(page, inventory_key, api):
    held = []
    page.route(_PREFS, lambda route: held.append(route))
    page.evaluate("k => { var c = celerpColumns('inventory'); c.set('vis', {[k]: false});"
                  " c.set('vis', {[k]: true}); }", inventory_key)
    _held_until(page, held, 1)
    _release_newest_first(page, held, 2)
    layout = saved_column_layout(api, "inventory", lambda l: (l.get("vis") or {}).get(inventory_key) is True)
    assert layout.get("vis") == {inventory_key: True}


def test_a_save_whose_answer_is_lost_still_lets_the_newer_one_win(page, inventory_key, api):
    held = []
    page.route(_PREFS, lambda route: held.append(route))
    page.evaluate("k => { var c = celerpColumns('inventory'); c.set('vis', {[k]: false});"
                  " c.set('vis', {[k]: true}); }", inventory_key)
    _held_until(page, held, 1)
    # The first save reaches the server but its answer is dropped on the way back.
    _release_newest_first(page, held, 2, drop_first=True)
    layout = saved_column_layout(api, "inventory", lambda l: (l.get("vis") or {}).get(inventory_key) is True)
    assert layout.get("vis") == {inventory_key: True}


def test_a_pending_save_cannot_undo_a_reset(page, inventory_key, api):
    held = []
    page.route(_PREFS, lambda route: held.append(route))
    page.evaluate("k => { celerpColumns('inventory').set('vis', {[k]: false});"
                  " celerpResetColumns(['inventory']); }", inventory_key)
    _held_until(page, held, 1)
    _release_newest_first(page, held, 2)
    page.wait_for_load_state("load")
    assert saved_column_layout(api, "inventory", lambda l: not l) == {}


def _browser_copy(page, values):
    page.evaluate("v => Object.keys(v).forEach(k => localStorage.setItem(k, v[k]))", values)


def test_a_browser_copy_with_one_bad_value_moves_its_good_values(page, ui_server, inventory_key, api):
    keys = {"celerp_cols_inventory": f'{{"{inventory_key}": false, "": true, "x": "yes"}}',
            "celerp_col_widths_inventory": f'{{"{inventory_key}": "120px", "other_col": "{"9" * 30}px"}}'}
    _browser_copy(page, keys)
    page.reload(wait_until="load")
    layout = saved_column_layout(api, "inventory", lambda l: "vis" in l and "widths" in l)
    assert layout == {"vis": {inventory_key: False}, "widths": {inventory_key: "120px"}}
    assert page.evaluate("ks => ks.map(k => localStorage.getItem(k))", list(keys)) == [None, None]


def test_a_browser_copy_is_moved_once(page, ui_server, inventory_key, api):
    """The move of an older browser copy runs on the first load only: it clears the copy, so the
    next load sends no keep-saved write and shows the server's setup."""
    keys = {"celerp_cols_inventory": f'{{"{inventory_key}": false}}',
            "celerp_col_order_inventory": f'["{inventory_key}"]',
            "celerp_col_widths_inventory": f'{{"{inventory_key}": "120px"}}'}
    column = page.locator(f'#data-table thead th[data-key="{inventory_key}"]')
    assert column.is_visible()  # shown by default: the copy hides it
    _browser_copy(page, keys)
    moves: list[str] = []
    page.on("request", lambda r: moves.append(r.url) if "/column-prefs/keep-saved" in r.url else None)
    page.reload(wait_until="load")
    layout = saved_column_layout(api, "inventory", lambda l: {"vis", "order", "widths"} <= set(l))
    assert layout == {"vis": {inventory_key: False}, "order": [inventory_key], "widths": {inventory_key: "120px"}}
    page.wait_for_timeout(300)
    assert len(moves) == 3
    assert page.evaluate("ks => ks.map(k => localStorage.getItem(k))", list(keys)) == [None] * 3

    moves.clear()
    page.reload(wait_until="load")
    htmx_idle(page)
    page.wait_for_timeout(500)
    assert moves == []
    assert page.evaluate("ks => ks.map(k => localStorage.getItem(k))", list(keys)) == [None] * 3
    assert not column.is_visible()


def test_a_browser_copy_never_replaces_a_part_the_user_has_saved(page, ui_server, inventory_key, api):
    # Saved through the page's own route, as a change on another device of this server would be.
    assert page.evaluate("""k => celerpFetch('/column-prefs', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({inventory: {vis: {[k]: true}}})}).then(r => r.status)""", inventory_key) == 204
    keys = {"celerp_cols_inventory": f'{{"{inventory_key}": false}}',
            "celerp_col_widths_inventory": f'{{"{inventory_key}": "120px"}}'}
    _browser_copy(page, keys)
    page.reload(wait_until="load")
    layout = saved_column_layout(api, "inventory", lambda l: "widths" in l)
    assert layout == {"vis": {inventory_key: True}, "widths": {inventory_key: "120px"}}
    assert page.locator(f'#data-table thead th[data-key="{inventory_key}"]').is_visible()
    page.wait_for_timeout(300)
    assert page.evaluate("ks => ks.map(k => localStorage.getItem(k))", list(keys)) == [None, None]


@pytest.mark.column_save_refused
def test_a_refused_part_of_the_browser_copy_stays_for_the_next_load(page, ui_server, inventory_key, api):
    keys = {"celerp_cols_inventory": f'{{"{inventory_key}": false}}',
            "celerp_col_widths_inventory": f'{{"{inventory_key}": "120px"}}'}
    _browser_copy(page, keys)

    def refuse_widths(route):
        if "widths" in (route.request.post_data or ""):
            route.fulfill(status=422, json={"detail": "refused"})
        else:
            route.continue_()
    page.route(_PREFS, refuse_widths)
    page.reload(wait_until="load")
    saved_column_layout(api, "inventory", lambda l: "vis" in l)
    page.wait_for_timeout(300)
    stored = page.evaluate("ks => ks.map(k => localStorage.getItem(k))", list(keys))
    assert stored == [None, keys["celerp_col_widths_inventory"]]


def test_a_reset_after_a_move_that_got_no_answer_holds_on_reload(page, ui_server, inventory_key, api):
    key = "celerp_cols_inventory"
    _browser_copy(page, {key: f'{{"{inventory_key}": false}}'})
    page.route(_PREFS, lambda route: route.abort())
    page.reload(wait_until="load")
    page.wait_for_timeout(300)
    assert page.evaluate("k => localStorage.getItem(k)", key) is not None
    page.unroute(_PREFS)
    with page.expect_navigation(wait_until="load"):
        page.evaluate("celerpResetColumns(['inventory'])")
    page.wait_for_timeout(500)  # a copy the reset left behind would be moved back by now
    assert page.evaluate("k => localStorage.getItem(k)", key) is None
    assert api.get("/companies/me/column-prefs").json() == {}


_REFUSAL = "Column setup refused for this test"


def _toggle(page, key):
    page.locator("#col-mgr-btn").click()
    page.locator(f'#col-mgr-menu input[value="{key}"]').click()


def _reorder(page, key):
    second = page.locator("#data-table thead th[data-key]").nth(1)
    drag = page.evaluate_handle("() => new DataTransfer()")
    second.dispatch_event("dragstart", {"dataTransfer": drag})
    page.locator(f'#data-table thead th[data-key="{key}"]').dispatch_event("dragover", {"dataTransfer": drag})
    page.locator(f'#data-table thead th[data-key="{key}"]').dispatch_event("drop", {"dataTransfer": drag})
    second.dispatch_event("dragend", {"dataTransfer": drag})


def _resize(page, key):
    box = page.locator(f'#data-table thead th[data-key="{key}"] .col-resize-handle').bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 60, y, steps=5)
    page.mouse.up()


def _reset(page, key):
    page.locator("#col-mgr-btn").click()
    page.locator("#col-mgr-reset").click()


@pytest.mark.column_save_refused
@pytest.mark.parametrize("change", [_toggle, _reorder, _resize, _reset], ids=["toggle", "reorder", "resize", "reset"])
def test_a_refused_column_save_shows_its_error(page, inventory_key, api, change):
    """Every way a user changes the columns (show or hide, drag to reorder, drag to resize,
    reset) tells them when the save is refused, instead of keeping a change that is not saved."""
    page.route(_PREFS, lambda route: route.fulfill(status=422, content_type="text/plain", body=_REFUSAL))
    url = page.url
    with page.expect_response(lambda r: "/column-prefs" in r.url and r.request.method == "POST") as answer:
        change(page, inventory_key)
    assert answer.value.status == 422
    expect(page.locator("#global-ui-error")).to_contain_text(_REFUSAL)
    assert page.url == url  # a refused reset does not reload to defaults it never saved
    assert api.get("/companies/me/column-prefs").json() == {}
