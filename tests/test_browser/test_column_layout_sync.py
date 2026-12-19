# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-073): a list's column layout follows the user from device to device. The
server copy wins over a browser's older cached copy; a browser's copy moves to the server once
when the server has none; a change is cached in the browser only after the server takes it; and
two devices end on the same layout. Each "device" is its own browser context (its own
localStorage) signed in as the same user."""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from ui.i18n import t

pytestmark = pytest.mark.browser

_LAYOUT_SAVE = "**/list-columns/**"


def _device(page, ui_server):
    """A second browser on the same account: same sign-in cookies, its own localStorage."""
    ctx = page.context.browser.new_context(base_url=ui_server)
    ctx.add_cookies(page.context.cookies())
    ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
    return ctx.new_page()


def _seed_local(page, ui_server, items: dict) -> None:
    """Leave a browser's own (older) copy in its localStorage before it opens the list."""
    page.goto(f"{ui_server}/static/app.css")
    page.evaluate("(kv) => { for (const k in kv) localStorage.setItem(k, kv[k]); }",
                  {k: json.dumps(v) for k, v in items.items()})


def _open(page, url, key):
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector(f"#data-table thead th[data-key='{key}']", state="attached", timeout=15000)


def _toggle(page, key):
    page.locator("#col-mgr-btn").click()
    # Wait until the save has reached the server (today's inventory save posts /inventory/columns).
    with page.expect_response(lambda r: r.request.method == "POST" and (
            "/list-columns/" in r.url or "/inventory/columns" in r.url)):
        page.locator(f"#col-mgr-menu input[value='{key}']").click()
    page.locator("#col-mgr-btn").click()


@pytest.fixture()
def stock(fresh_company, real_column_layouts):
    r = fresh_company.post("/items", json={"sku": "SYNC-1", "name": "Sync ring", "quantity": 1, "sell_by": "piece",
                                           "barcode": "123"})
    assert r.status_code in (200, 201), r.text
    return fresh_company


@pytest.fixture()
def customer(fresh_company, real_column_layouts):
    r = fresh_company.post("/crm/contacts", json={"name": "Sync Customer", "contact_type": "customer",
                                                  "phone": "+1 555 0100", "email": "sync@example.com"})
    assert r.status_code in (200, 201), r.text
    return fresh_company


def test_the_server_copy_wins_over_an_older_browser_copy(page, ui_server, stock):
    # Device B kept an older copy that shows Barcode.
    b = _device(page, ui_server)
    _seed_local(b, ui_server, {"celerp_cols_inventory": {"barcode": True}})
    # Device A hides Barcode: the server copy.
    _open(page, f"{ui_server}/inventory", "barcode")
    _toggle(page, "barcode")
    expect(page.locator("#data-table thead th[data-key='barcode']")).to_be_hidden()

    _open(b, f"{ui_server}/inventory", "barcode")
    expect(b.locator("#data-table thead th[data-key='barcode']")).to_be_hidden()
    # The browser's cache now holds the server copy.
    assert json.loads(b.evaluate("localStorage.getItem('celerp_cols_inventory')"))["barcode"] is False
    b.context.close()


def test_a_browser_copy_moves_to_the_server_once_when_it_has_none(page, ui_server, customer):
    _seed_local(page, ui_server, {"celerp_cols_customers": {"phone": False}})
    with page.expect_response(lambda r: "/list-columns/customers" in r.url):
        _open(page, f"{ui_server}/contacts/customers", "phone")
    expect(page.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
    saved = customer.get("/companies/me/column-layouts/customers").json()["layout"]
    assert saved["visible"]["phone"] is False and saved["updated_at"]

    # Another browser with nothing cached shows the migrated layout, and sends no copy of its own.
    b = _device(page, ui_server)
    sent = []
    b.on("request", lambda r: sent.append(r.url) if "/list-columns/" in r.url else None)
    _open(b, f"{ui_server}/contacts/customers", "phone")
    expect(b.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
    assert sent == []
    b.context.close()


def test_a_change_is_cached_only_after_the_server_takes_it(page, ui_server, customer):
    _open(page, f"{ui_server}/contacts/customers", "phone")
    page.route(_LAYOUT_SAVE, lambda route: route.abort())
    page.locator("#col-mgr-btn").click()
    page.locator("#col-mgr-menu input[value='phone']").click()
    page.wait_for_timeout(300)
    # The server refused it: the browser keeps no copy the server does not have.
    assert page.evaluate("localStorage.getItem('celerp_cols_customers')") is None
    assert customer.get("/companies/me/column-layouts/customers").json()["layout"] is None

    page.unroute(_LAYOUT_SAVE)
    with page.expect_response(lambda r: "/list-columns/" in r.url and r.request.method == "POST"):
        page.locator("#col-mgr-menu input[value='email']").click()
    saved = customer.get("/companies/me/column-layouts/customers").json()["layout"]
    page.wait_for_function("localStorage.getItem('celerp_col_stamp_customers') !== null")
    assert page.evaluate("localStorage.getItem('celerp_col_stamp_customers')") == saved["updated_at"]
    assert saved["visible"]["email"] is False


def test_two_devices_end_on_the_same_layout(page, ui_server, customer):
    url = f"{ui_server}/contacts/customers"
    _open(page, url, "phone")
    _toggle(page, "phone")  # A hides Phone

    b = _device(page, ui_server)
    _open(b, url, "phone")
    expect(b.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
    _toggle(b, "email")  # B, later, hides Email too

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#data-table thead th[data-key='email']", state="attached")
    for dev in (page, b):
        expect(dev.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
        expect(dev.locator("#data-table thead th[data-key='email']")).to_be_hidden()
        expect(dev.locator("#data-table thead th[data-key='name']")).to_be_visible()
    b.context.close()


def test_a_saved_layout_survives_a_reload_from_the_server_copy(page, ui_server, customer):
    """B1 follow-up: the save reaches the server (no stub), and a reload with the browser's
    own copy wiped still opens the list as it was saved."""
    url = f"{ui_server}/contacts/customers"
    _open(page, url, "phone")
    expect(page.locator("#data-table thead th[data-key='phone']")).to_be_visible()
    _toggle(page, "phone")
    expect(page.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
    assert customer.get("/companies/me/column-layouts/customers").json()["layout"]["visible"]["phone"] is False
    page.evaluate("localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#data-table thead th[data-key='phone']", state="attached", timeout=15000)
    expect(page.locator("#data-table thead th[data-key='phone']")).to_be_hidden()
    expect(page.locator("#data-table thead th[data-key='email']")).to_be_visible()


# GEN-084: a category's own attribute keys are free text. A Thai key and one with % must save to
# the server like any other, and a save the server refuses is shown, never dropped silently.
_THAI, _PCT = "ขนาด", "gold_%"


@pytest.fixture()
def gold(fresh_company, real_column_layouts):
    r = fresh_company.patch("/companies/me/category-schema/Gold", json={"fields": [
        {"key": _THAI, "label": "Size TH", "type": "text"},
        {"key": _PCT, "label": "Gold pct", "type": "number"}]})
    assert r.status_code == 200, r.text
    r = fresh_company.post("/items", json={"sku": "GOLD-1", "name": "Gold ring", "quantity": 1,
                                           "sell_by": "piece", "category": "Gold"})
    assert r.status_code in (200, 201), r.text
    return fresh_company


def test_a_layout_naming_unicode_column_keys_saves_on_the_server(page, ui_server, gold):
    url = f"{ui_server}/inventory?category=Gold"
    _open(page, url, _THAI)
    page.locator("#col-mgr-btn").click()
    for key in (_THAI, _PCT):
        with page.expect_response(lambda r: "/list-columns/" in r.url and r.request.method == "POST") as answer:
            page.locator(f"#col-mgr-menu input[value='{key}']").click()
        assert answer.value.status == 200
    page.locator("#col-mgr-btn").click()
    saved = gold.get("/companies/me/column-layouts/inventory").json()["layout"]
    assert saved["visible"][_THAI] is False and saved["visible"][_PCT] is False
    expect(page.locator(".toast--error")).to_have_count(0)

    page.evaluate("localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(f"#data-table thead th[data-key='{_THAI}']", state="attached", timeout=15000)
    for key in (_THAI, _PCT):
        expect(page.locator(f"#data-table thead th[data-key='{key}']")).to_be_hidden()
    expect(page.locator("#data-table thead th[data-key='name']")).to_be_visible()


def test_a_refused_layout_save_shows_an_error(page, ui_server, gold):
    _open(page, f"{ui_server}/inventory?category=Gold", _THAI)
    page.route(_LAYOUT_SAVE, lambda route: route.fulfill(status=422, json={"error": "not_saved"}))
    page.locator("#col-mgr-btn").click()
    page.locator(f"#col-mgr-menu input[value='{_THAI}']").click()
    expect(page.locator(".toast--error")).to_contain_text(t("shell.columns_not_saved", "en"))
    page.unroute(_LAYOUT_SAVE)


# A schema key has no length limit (a long imported header becomes one): a layout naming a
# 120-character key saves on the server and comes back after a reload.
_LONG = "long_header_" + "x" * 108


@pytest.fixture()
def long_key(fresh_company, real_column_layouts):
    r = fresh_company.patch("/companies/me/category-schema/Imported", json={"fields": [
        {"key": _LONG, "label": "Long header", "type": "text"}]})
    assert r.status_code == 200, r.text
    r = fresh_company.post("/items", json={"sku": "IMP-1", "name": "Imported item", "quantity": 1,
                                           "sell_by": "piece", "category": "Imported"})
    assert r.status_code in (200, 201), r.text
    return fresh_company


def test_a_layout_naming_a_120_character_key_saves_and_survives_a_reload(page, ui_server, long_key):
    assert len(_LONG) == 120
    _open(page, f"{ui_server}/inventory?category=Imported", _LONG)
    page.locator("#col-mgr-btn").click()
    with page.expect_response(lambda r: "/list-columns/" in r.url and r.request.method == "POST") as answer:
        page.locator(f"#col-mgr-menu input[value='{_LONG}']").click()
    assert answer.value.status == 200
    page.locator("#col-mgr-btn").click()
    assert long_key.get("/companies/me/column-layouts/inventory").json()["layout"]["visible"][_LONG] is False
    page.evaluate("localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(f"#data-table thead th[data-key='{_LONG}']", state="attached", timeout=15000)
    expect(page.locator(f"#data-table thead th[data-key='{_LONG}']")).to_be_hidden()
    expect(page.locator(".toast--error")).to_have_count(0)


# A schema key is free text, quotes and backslashes included. The column manager finds a column
# by its key in selectors, so such a key must hide, show and reorder like any other, and the
# saved layout must apply again after a reload.
_ODD = 'size "in"\\mm'


def _attr(key: str) -> str:
    """``key`` as a CSS attribute-selector string, for this test's own locators."""
    return '"' + key.replace("\\", "\\\\").replace('"', '\\"') + '"'


@pytest.fixture()
def odd_key(fresh_company, real_column_layouts):
    r = fresh_company.patch("/companies/me/category-schema/Odd", json={"fields": [
        {"key": _ODD, "label": "Odd size", "type": "text"}]})
    assert r.status_code == 200, r.text
    r = fresh_company.post("/items", json={"sku": "ODD-1", "name": "Odd item", "quantity": 1,
                                           "sell_by": "piece", "category": "Odd"})
    assert r.status_code in (200, 201), r.text
    return fresh_company


def test_a_key_with_a_quote_and_a_backslash_hides_shows_and_reorders(page, ui_server, odd_key):
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    th = f"#data-table thead th[data-key={_attr(_ODD)}]"
    box = f"#col-mgr-menu input[value={_attr(_ODD)}]"
    saved = lambda r: "/list-columns/" in r.url and r.request.method == "POST" and r.status == 200

    page.goto(f"{ui_server}/inventory?category=Odd", wait_until="domcontentloaded")
    page.wait_for_selector(th, state="attached", timeout=15000)
    expect(page.locator(th)).to_be_visible()
    page.locator("#col-mgr-btn").click()
    for shown in (False, True):
        with page.expect_response(saved):
            page.locator(box).click()
            assert not errors, errors  # an unescaped key throws here, before any save is sent
        expect(page.locator(th)).to_be_visible() if shown else expect(page.locator(th)).to_be_hidden()
    page.locator("#col-mgr-btn").click()

    # Drag it in front of Name (the header's own HTML5 drag events: the column sits far off to
    # the side, where a pointer drag would pick up whichever header scrolled under it).
    name = page.locator("#data-table thead th[data-key='name']")
    drag = page.evaluate_handle("() => new DataTransfer()")
    with page.expect_response(saved):
        page.locator(th).dispatch_event("dragstart", {"dataTransfer": drag})
        name.dispatch_event("dragover", {"dataTransfer": drag})
        name.dispatch_event("drop", {"dataTransfer": drag})
    page.locator(th).dispatch_event("dragend", {"dataTransfer": drag})
    keys = page.eval_on_selector_all("#data-table thead th[data-key]", "ths => ths.map(t => t.dataset.key)")
    assert keys.index(_ODD) < keys.index("name"), keys

    # Hide it again, then reload with the browser's copy wiped: the server copy applies.
    page.locator("#col-mgr-btn").click()
    with page.expect_response(saved):
        page.locator(box).click()
    page.locator("#col-mgr-btn").click()
    layout = odd_key.get("/companies/me/column-layouts/inventory").json()["layout"]
    assert layout["visible"][_ODD] is False and layout["order"].index(_ODD) < layout["order"].index("name")
    page.evaluate("localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(th, state="attached", timeout=15000)
    expect(page.locator(th)).to_be_hidden()
    keys = page.eval_on_selector_all("#data-table thead th[data-key]", "ths => ths.map(t => t.dataset.key)")
    assert keys.index(_ODD) < keys.index("name"), keys
    assert not errors, errors


# A schema key has no length limit and may hold a non-breaking space from a pasted header; a layout
# takes neither over 255 characters nor unprintable ones. Such a column is left out of what is saved,
# so every other column of its list still saves.
_UNKEPT = {"over-255-chars": "k" * 256, "non-breaking-space": "Stone\u00a0size"}


@pytest.mark.parametrize("key", _UNKEPT.values(), ids=_UNKEPT.keys())
def test_a_key_no_layout_can_hold_does_not_block_the_other_columns(page, ui_server, fresh_company,
                                                                  real_column_layouts, key):
    r = fresh_company.patch("/companies/me/category-schema/Pasted", json={"fields": [
        {"key": key, "label": "Pasted header", "type": "text"},
        {"key": "\u0e02\u0e19\u0e32\u0e14", "label": "Size", "type": "text"}]})
    assert r.status_code == 200, r.text
    r = fresh_company.post("/items", json={"sku": "PASTE-1", "name": "Pasted item", "quantity": 1,
                                           "sell_by": "piece", "category": "Pasted"})
    assert r.status_code in (200, 201), r.text
    thai = "\u0e02\u0e19\u0e32\u0e14"
    _open(page, f"{ui_server}/inventory?category=Pasted", thai)
    page.locator("#col-mgr-btn").click()
    # Both hidden: the page honours both at once, and the save is taken.
    for k in (key, thai):
        with page.expect_response(lambda r: "/list-columns/" in r.url and r.request.method == "POST") as answer:
            page.locator(f"#col-mgr-menu input[value='{k}']").click()
        assert answer.value.status == 200
        expect(page.locator(f"#data-table thead th[data-key='{k}']")).to_be_hidden()
    expect(page.locator(".toast--error")).to_have_count(0)
    visible = fresh_company.get("/companies/me/column-layouts/inventory").json()["layout"]["visible"]
    assert visible[thai] is False and key not in visible

    page.evaluate("localStorage.clear()")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(f"#data-table thead th[data-key='{thai}']", state="attached", timeout=15000)
    expect(page.locator(f"#data-table thead th[data-key='{thai}']")).to_be_hidden()
