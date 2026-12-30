# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""On every list page the top bar fits a phone, a tablet and a desktop window in English and German:
every control is on screen, none overlaps another, the search box keeps room to type, and the
company and language names are shown whole. Up to tablet width the search takes a full row of
its own, whatever the company is called."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page

from .conftest import settled_boxes

pytestmark = pytest.mark.browser

_CONTROLS = {
    "menu": ".topbar .sidebar-toggle",
    "search": ".topbar .global-search-input",
    "search help": ".topbar .global-search-help",
    "company": ".topbar .company-switcher-select",
    "globe": ".topbar .lang-switcher__globe",
    "language": ".topbar .lang-switcher-wrap .combobox-input",
    "bell": ".topbar .notif-bell-btn",
    "user": ".topbar .user-menu__trigger",
}

# Width the text of a control needs, against the width it is given (both in px).
_TEXT_FIT_JS = """(el) => {
  const c = document.createElement('canvas').getContext('2d');
  const cs = getComputedStyle(el);
  c.font = cs.fontStyle + ' ' + cs.fontWeight + ' ' + cs.fontSize + ' ' + cs.fontFamily;
  const text = el.tagName === 'SELECT' ? el.options[el.selectedIndex].text : el.value;
  const pad = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight)
    + parseFloat(cs.borderLeftWidth) + parseFloat(cs.borderRightWidth)
    + (el.tagName === 'SELECT' ? 16 : 0);
  return {need: Math.ceil(c.measureText(text).width + pad), have: el.getBoundingClientRect().width, text};
}"""


def _boxes(page: Page) -> dict:
    """Every shown control's box, all read in one settled layout (settled_boxes)."""
    names = list(_CONTROLS)
    return {name: box for name, box in zip(names, settled_boxes(page, *_CONTROLS.values()))
            if box["width"] > 0 and box["height"] > 0}


def _overlap(a: dict, b: dict) -> bool:
    return (a["x"] < b["x"] + b["width"] - 0.5 and b["x"] < a["x"] + a["width"] - 0.5
            and a["y"] < b["y"] + b["height"] - 0.5 and b["y"] < a["y"] + a["height"] - 0.5)


@pytest.mark.parametrize("path", ["/inventory", "/docs", "/lists"])
@pytest.mark.parametrize("lang", ["en", "de"])
@pytest.mark.parametrize("width", [320, 390, 480, 768, 1280])
def test_topbar_controls_fit_without_overlap(page: Page, fresh_company, ui_server, lang, width, path):
    page.context.add_cookies([{"name": "celerp_lang", "value": lang, "url": ui_server}])
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(path)
    page.wait_for_selector(_CONTROLS["company"], state="visible")
    page.wait_for_load_state("load")

    boxes = _boxes(page)
    assert {"search", "company", "language", "bell", "user"} <= boxes.keys(), boxes.keys()
    if width <= 768:
        assert "menu" in boxes
        _assert_search_has_its_own_row(boxes, width)

    for name, b in boxes.items():
        assert b["x"] >= 0 and b["x"] + b["width"] <= width + 0.5, f"{name} off screen: {b}"
    names = sorted(boxes)
    for i, a in enumerate(names):
        for other in names[i + 1:]:
            if {a, other} == {"search", "search help"}:
                continue  # the help button sits inside the search box by design
            assert not _overlap(boxes[a], boxes[other]), f"{a} overlaps {other}: {boxes[a]} {boxes[other]}"

    assert boxes["search"]["width"] >= 200, f"search box too narrow to type in: {boxes['search']}"
    # A placeholder longer than the box ends in a visible ellipsis, never a hard cut.
    ph = page.locator(_CONTROLS["search"]).evaluate("""(el) => {
      const c = document.createElement('canvas').getContext('2d');
      const cs = getComputedStyle(el);
      c.font = cs.fontStyle + ' ' + cs.fontWeight + ' ' + cs.fontSize + ' ' + cs.fontFamily;
      return {need: Math.ceil(c.measureText(el.placeholder).width), overflow: cs.textOverflow,
              have: el.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight)};
    }""")
    assert ph["need"] <= ph["have"] + 1 or ph["overflow"] == "ellipsis", f"search placeholder is cut: {ph}"
    for name in ("company", "language"):
        fit = page.locator(_CONTROLS[name]).first.evaluate(_TEXT_FIT_JS)
        assert fit["need"] <= fit["have"] + 1, f"{name} '{fit['text']}' is cut: {fit}"


def _assert_search_has_its_own_row(boxes: dict, width: int) -> None:
    """The search spans the bar's width (less its 12px padding) on a row no other control shares."""
    search = boxes["search"]
    assert search["width"] >= width - 24 - 40, f"search does not span its row: {search}"
    for name, b in boxes.items():
        if name not in ("search", "search help"):
            assert b["y"] + b["height"] <= search["y"] + 0.5, f"{name} shares the search row: {b} {search}"


@pytest.mark.parametrize("lang", ["en", "de"])
@pytest.mark.parametrize("width", [320, 390, 480, 768])
@pytest.mark.parametrize("chars", [0, 12, 40])
def test_phone_search_keeps_its_row_whatever_the_company_name(page: Page, fresh_company, ui_server,
                                                              lang, width, chars):
    """A long company name wraps onto a row of its own and shows whole; the search keeps its
    full row below the controls and every control stays on screen."""
    page.context.add_cookies([{"name": "celerp_lang", "value": lang, "url": ui_server}])
    page.set_viewport_size({"width": width, "height": 800})
    page.goto("/inventory")
    page.wait_for_selector(_CONTROLS["company"], state="visible")
    page.wait_for_load_state("load")
    page.locator(_CONTROLS["company"]).evaluate(
        "(el, name) => { el.options[el.selectedIndex].text = name; }", "Company " + "x" * chars)
    boxes = _boxes(page)
    for name, b in boxes.items():
        assert b["x"] >= 0 and b["x"] + b["width"] <= width + 0.5, f"{name} off screen: {b}"
    _assert_search_has_its_own_row(boxes, width)
    fit = page.locator(_CONTROLS["company"]).evaluate(_TEXT_FIT_JS)
    if fit["need"] <= width - 24:
        assert fit["need"] <= fit["have"] + 1, f"company '{fit['text']}' is cut: {fit}"
    else:  # a name wider than the screen takes the whole of its row
        assert fit["have"] >= width - 24 - 1, f"company '{fit['text']}' does not take its row: {fit}"


@pytest.mark.parametrize("width", [390, 1440])
def test_top_bar_stays_anchored_when_the_page_scrolls(page: Page, ui_server, api, width):
    """GEN-043: scrolling a long page keeps the top bar at the top of the window, above the
    content, and a frozen table header sits directly under it."""
    for i in range(30):
        api.post("/items", json={"sku": f"ANCH-{width}-{i:02d}", "name": f"Anchor {i}", "quantity": 1, "sell_by": "piece"})
    page.set_viewport_size({"width": width, "height": 700})
    page.goto(f"{ui_server}/inventory", wait_until="domcontentloaded")
    page.wait_for_selector("#data-table thead th[data-key]")
    page.evaluate("window.scrollTo(0, 400)")
    page.wait_for_timeout(300)
    bar = page.locator(".topbar").bounding_box()
    assert bar["y"] == 0, bar
    head = page.locator("table.sticky-head > thead").bounding_box()
    assert head["y"] >= bar["y"] + bar["height"] - 1, (bar, head)
    assert page.evaluate("(() => { const b = document.querySelector('.topbar').getBoundingClientRect(); return document.elementFromPoint(b.x + b.width / 2, 4).closest('.topbar') !== null; })()")


@pytest.mark.parametrize("width", [769, 1440])
def test_logo_fits_the_top_bar_height(page: Page, ui_server, width):
    """GEN-042: the logo block above the menu is as tall as the top bar, and the logo sits inside it."""
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{ui_server}/dashboard", wait_until="domcontentloaded")
    page.wait_for_selector(".sidebar-logo")
    wrap, logo = page.locator(".sidebar-logo-wrap").bounding_box(), page.locator(".sidebar-logo").bounding_box()
    bar = page.locator(".topbar").bounding_box()
    assert abs(wrap["height"] - bar["height"]) <= 1, (wrap, bar)
    assert logo["y"] >= wrap["y"] and logo["y"] + logo["height"] <= wrap["y"] + wrap["height"], (wrap, logo)
    assert logo["x"] >= wrap["x"] and logo["x"] + logo["width"] <= wrap["x"] + wrap["width"], (wrap, logo)


@pytest.mark.parametrize("width", [1440, 1280])
@pytest.mark.parametrize("path", ["/docs?type=purchase_order&view=drafts&preset=all", "/docs?type=invoice&view=drafts&preset=all", "/docs?type=bill&view=drafts&preset=all"])
def test_german_document_lists_do_not_scroll_sideways(page: Page, fresh_company, ui_server, width, path):
    """German column headers fit: the document lists have no horizontal scroll (GEN-062)."""
    for dt in ("purchase_order", "invoice", "bill"):
        assert fresh_company.post("/docs", json={"doc_type": dt, "status": "draft", "issue_date": "2026-11-01"}).status_code < 300
    page.context.add_cookies([{"name": "celerp_lang", "value": "de", "url": ui_server}])
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(path)
    page.wait_for_selector("#doc-table th", state="attached")
    page.wait_for_timeout(300)
    assert page.evaluate("() => [...document.querySelectorAll('*')].some(e => e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible' && e.matches('.table-scroll, .data-table-wrap, main, .content'))") is False
    assert page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")
