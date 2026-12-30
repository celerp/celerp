# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: one user's column setup is the same on every device. Two browser contexts
stand for two devices signed in as the same user; a column hidden or shown on either is what
the other shows on its next visit, even when that device has opened the list before."""
from __future__ import annotations

import uuid

import pytest

from .conftest import saved_column_layout, session_cookies

pytestmark = pytest.mark.browser

_SHOWN = ("(k) => { var th = document.querySelector('#data-table thead th[data-key=\"' + k + '\"]');"
          " return !!th && th.offsetParent !== null; }")


@pytest.fixture
def other_device(browser_context, ui_server, seeded_user):
    ctx = browser_context.browser.new_context(base_url=ui_server)
    ctx.add_cookies(session_cookies(seeded_user))
    ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
    yield ctx.new_page()
    ctx.close()


def _open(page, ui_server):
    page.goto(f"{ui_server}/inventory", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table thead th[data-key]", state="attached", timeout=10000)


def _toggle(page, key):
    page.locator("#col-mgr-btn").click()
    page.locator(f"#col-chk-{key}").click()
    page.keyboard.press("Escape")


def test_a_column_change_on_one_device_shows_on_the_other(page, other_device, ui_server, api):
    for _ in range(2):
        api.post("/items", json={"sku": f"DEV-{uuid.uuid4().hex[:8]}", "name": "Device Item",
                                 "quantity": 1, "sell_by": "piece"}).raise_for_status()
    _open(other_device, ui_server)  # the second device has opened the list before
    _open(page, ui_server)
    key = page.locator("#col-mgr-menu input[name=cols]:checked").first.get_attribute("value")
    assert page.evaluate(_SHOWN, key)

    _toggle(page, key)
    saved_column_layout(api, "inventory", lambda l: (l.get("vis") or {}).get(key) is False)
    _open(other_device, ui_server)
    assert not other_device.evaluate(_SHOWN, key), f"column {key} hidden on one device still shows on the other"

    _toggle(other_device, key)
    saved_column_layout(api, "inventory", lambda l: (l.get("vis") or {}).get(key) is True)
    _open(page, ui_server)
    assert page.evaluate(_SHOWN, key), f"column {key} shown again on one device stays hidden on the other"


def test_the_picker_lists_columns_in_the_saved_order(page, ui_server, api):
    """The column picker opens in the order the user saved, not the schema's."""
    api.post("/items", json={"sku": f"ORD-{uuid.uuid4().hex[:8]}", "name": "Order Item",
                             "quantity": 1, "sell_by": "piece"}).raise_for_status()
    _open(page, ui_server)
    picker = "() => Array.from(document.querySelectorAll('#col-mgr-menu label[data-col]')).map(l => l.dataset.col)"
    order = list(reversed(page.evaluate(picker)))
    page.evaluate("(order) => celerpColumns('inventory').set('order', order)", order)
    saved_column_layout(api, "inventory", lambda l: l.get("order") == order)
    _open(page, ui_server)
    assert page.evaluate(picker) == order


def test_a_saved_setup_shows_on_a_browser_whose_storage_was_cleared(page, ui_server, api):
    """The setup lives on the server, not in the browser: clearing the browser's storage (a new
    browser, a private window, cleared site data) still shows the columns the user saved."""
    api.post("/items", json={"sku": f"CLR-{uuid.uuid4().hex[:8]}", "name": "Cleared Item",
                             "quantity": 1, "sell_by": "piece"}).raise_for_status()
    _open(page, ui_server)
    key = page.locator("#col-mgr-menu input[name=cols]:checked").first.get_attribute("value")
    _toggle(page, key)
    saved_column_layout(api, "inventory", lambda l: (l.get("vis") or {}).get(key) is False)
    page.evaluate("localStorage.clear()")
    _open(page, ui_server)
    assert not page.evaluate(_SHOWN, key), f"column {key} saved hidden shows again once the browser storage is cleared"


def test_a_user_with_no_saved_setup_sees_the_default_columns(page, ui_server, api):
    """Nothing saved and no browser copy: the list opens with its default columns, sends no
    column setup write and raises no script error."""
    api.post("/items", json={"sku": f"DEF-{uuid.uuid4().hex[:8]}", "name": "Default Item",
                             "quantity": 1, "sell_by": "piece"}).raise_for_status()
    assert api.get("/companies/me/column-prefs").json() == {}
    errors: list[str] = []
    writes: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: writes.append(r.url) if "/column-prefs" in r.url else None)
    _open(page, ui_server)
    page.wait_for_timeout(500)
    defaults = page.eval_on_selector_all("#col-mgr-menu input[name=cols]:checked", "cs => cs.map(c => c.value)")
    assert defaults and all(page.evaluate(_SHOWN, k) for k in defaults)
    assert (errors, writes) == ([], [])
    assert api.get("/companies/me/column-prefs").json() == {}
