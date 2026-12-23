# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-084): a category's attribute keys are free text, and each becomes a column of
the item list. A key in any script, with a quote, a backslash or a non-breaking space hides,
shows, reorders and saves like any other. A key longer than a saved setup can hold is left out of
the save, so the other columns of its list still save."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import saved_column_layout

pytestmark = pytest.mark.browser

_THAI, _PCT, _NBSP = "\u0e02\u0e19\u0e32\u0e14", "gold_%", "Stone\u00a0size"
_ODD = 'size "in"\\mm'
_LONG = "long_header_" + "x" * 108  # 120 characters; a setup holds keys of up to 100


def _attr(key: str) -> str:
    """``key`` as a CSS attribute-selector string, for this test's own locators."""
    return '"' + key.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _th(page, key: str):
    return page.locator(f"#data-table thead th[data-key={_attr(key)}]")


def _box(page, key: str):
    return page.locator(f"#col-mgr-menu input[value={_attr(key)}]")


def _saved(r) -> bool:
    return "/column-prefs" in r.url and r.request.method == "POST"


def _open_list(page, ui_server, client, *keys: str) -> None:
    """The item list of a category holding one item and an attribute for each key."""
    r = client.patch("/companies/me/category-schema/Pasted", json={
        "fields": [{"key": k, "label": f"Column {i}", "type": "text"} for i, k in enumerate(keys)]})
    assert r.status_code == 200, r.text
    r = client.post("/items", json={"sku": "PASTE-1", "name": "Pasted item", "quantity": 1,
                                    "sell_by": "piece", "category": "Pasted"})
    assert r.status_code in (200, 201), r.text
    page.goto(f"{ui_server}/inventory?category=Pasted", wait_until="domcontentloaded")
    _th(page, keys[0]).wait_for(state="attached", timeout=15000)


def _reload(page, key: str) -> None:
    page.reload(wait_until="domcontentloaded")
    _th(page, key).wait_for(state="attached", timeout=15000)


def test_unicode_and_spaced_keys_hide_and_stay_hidden(page, ui_server, fresh_company):
    keys = (_THAI, _PCT, _NBSP)
    _open_list(page, ui_server, fresh_company, *keys)
    page.locator("#col-mgr-btn").click()
    for key in keys:
        with page.expect_response(_saved) as answer:
            _box(page, key).click()
        assert answer.value.status == 204
    vis = saved_column_layout(fresh_company, "inventory", lambda l: (l.get("vis") or {}).get(_NBSP) is False)["vis"]
    assert [vis[k] for k in keys] == [False] * 3
    _reload(page, _THAI)
    for key in keys:
        expect(_th(page, key)).to_be_hidden()
    expect(_th(page, "name")).to_be_visible()


def test_a_key_with_a_quote_and_a_backslash_hides_shows_and_reorders(page, ui_server, fresh_company):
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    _open_list(page, ui_server, fresh_company, _ODD)
    expect(_th(page, _ODD)).to_be_visible()
    page.locator("#col-mgr-btn").click()
    for shown in (False, True):
        with page.expect_response(_saved):
            _box(page, _ODD).click()
            assert not errors, errors  # an unescaped key throws here, before any save is sent
        expect(_th(page, _ODD)).to_be_visible() if shown else expect(_th(page, _ODD)).to_be_hidden()
    page.locator("#col-mgr-btn").click()

    # Drag it in front of Name (the header's own HTML5 drag events: the column sits far off to
    # the side, where a pointer drag would pick up whichever header scrolled under it).
    drag = page.evaluate_handle("() => new DataTransfer()")
    with page.expect_response(_saved):
        _th(page, _ODD).dispatch_event("dragstart", {"dataTransfer": drag})
        _th(page, "name").dispatch_event("dragover", {"dataTransfer": drag})
        _th(page, "name").dispatch_event("drop", {"dataTransfer": drag})
    _th(page, _ODD).dispatch_event("dragend", {"dataTransfer": drag})

    def in_front() -> bool:
        keys = page.eval_on_selector_all("#data-table thead th[data-key]", "ths => ths.map(t => t.dataset.key)")
        return keys.index(_ODD) < keys.index("name")
    assert in_front()
    _reload(page, _ODD)
    assert in_front()
    assert not errors, errors


def test_a_key_too_long_for_a_setup_does_not_block_the_other_columns(page, ui_server, fresh_company):
    _open_list(page, ui_server, fresh_company, _THAI, _LONG)
    page.locator("#col-mgr-btn").click()
    for key in (_LONG, _THAI):  # both hide on the page at once, and each save is taken
        with page.expect_response(_saved) as answer:
            _box(page, key).click()
        assert answer.value.status == 204
        expect(_th(page, key)).to_be_hidden()
    vis = saved_column_layout(fresh_company, "inventory", lambda l: (l.get("vis") or {}).get(_THAI) is False)["vis"]
    assert _LONG not in vis
    _reload(page, _THAI)
    expect(_th(page, _THAI)).to_be_hidden()


def test_a_key_with_a_control_character_is_left_out_of_the_save(page, ui_server, fresh_company):
    """The server refuses a key with a control character; the page leaves it out of the save, so
    the user's other columns are still saved."""
    _open_list(page, ui_server, fresh_company, _THAI, _PCT)
    with page.expect_response(_saved) as answer:
        page.evaluate("ks => celerpColumns('inventory').set('vis', Object.fromEntries(ks.map(k => [k, false])))",
                      [_THAI, "tab\there", _PCT, "bell\x07"])
    assert answer.value.status == 204
    vis = saved_column_layout(fresh_company, "inventory", lambda l: bool(l.get("vis")))["vis"]
    assert vis == {_THAI: False, _PCT: False}
