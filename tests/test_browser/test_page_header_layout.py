# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""List kit headers, search fields and inventory tabs fit on phone and desktop in English and German."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page

from ui.i18n import t
from .conftest import wait_for_topbar

pytestmark = pytest.mark.browser

# Width the placeholder needs, against the room the input gives it (both in px).
_PLACEHOLDER_FIT_JS = """(el) => {
  const c = document.createElement('canvas').getContext('2d');
  const cs = getComputedStyle(el);
  c.font = cs.fontStyle + ' ' + cs.fontWeight + ' ' + cs.fontSize + ' ' + cs.fontFamily;
  return {need: Math.ceil(c.measureText(el.placeholder).width), have: el.clientWidth
    - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight), text: el.placeholder, overflow: cs.textOverflow};
}"""


def _overlap(a: dict, b: dict) -> bool:
    return (a["x"] < b["x"] + b["width"] - 0.5 and b["x"] < a["x"] + a["width"] - 0.5
            and a["y"] < b["y"] + b["height"] - 0.5 and b["y"] < a["y"] + a["height"] - 0.5)


def _open(page: Page, ui_server: str, lang: str, width: int, path: str = "/inventory") -> None:
    page.context.add_cookies([{"name": "celerp_lang", "value": lang, "url": ui_server}])
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(path)
    page.wait_for_selector(".list-filters #search-input", state="visible")
    page.wait_for_load_state("load")
    wait_for_topbar(page)


_KIT_BOXES_JS = """async (main) => {
  await document.fonts.ready;
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  const box = el => { const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, width: r.width, height: r.height}; };
  const header = main.querySelector('.page-header');
  const boxes = {title: box(header.querySelector('.page-title'))};
  const summary = header.querySelector('.page-subtitle');
  if (summary && summary.getBoundingClientRect().height) boxes.summary = box(summary);
  // The inventory toolbar groups its buttons in a wrapper the status view swaps; count the shown ones.
  for (const b of header.querySelectorAll('.page-actions .btn')) if (b.getClientRects().length) boxes['button ' + b.innerText] = box(b);
  const filtersEl = main.querySelector('.list-filters');
  // The room inside the filter panel, whose own edges line up with the page.
  const fcs = getComputedStyle(filtersEl);
  const filtersRoom = filtersEl.clientWidth - parseFloat(fcs.paddingLeft) - parseFloat(fcs.paddingRight);
  const resetEl = filtersEl.querySelector('.filter-reset');
  return {header: boxes, whole: box(header), filters: box(filtersEl),
          filters_room: filtersRoom,
          reset: resetEl ? box(resetEl) : null,
          caption: box(main.querySelector('label[for="search-input"]')),
          help: main.querySelector('.list-filters .global-search-help')?.getBoundingClientRect().toJSON(),
          search: box(main.querySelector('.list-filters #search-input'))};
}"""


@pytest.mark.parametrize("path", ["/inventory", "/docs", "/lists"])
@pytest.mark.parametrize("lang", ["en", "de"])
@pytest.mark.parametrize("width", [390, 900, 1280])
def test_list_page_kit_header_and_search_without_overlap(page: Page, fresh_company, ui_server, lang, width, path):
    _open(page, ui_server, lang, width, path)
    got = page.locator(".main-content").evaluate(_KIT_BOXES_JS)
    boxes = got["header"]
    if path == "/inventory":
        expected_buttons = {
            t("btn.add_item", lang),
            t("btn.export_csv", lang),
            t("btn.import", lang),
            t("inv.customize_fields", lang),
        }
        got_buttons = {name.removeprefix("button ").strip() for name in boxes if name.startswith("button ")}
        assert got_buttons == expected_buttons, f"unexpected inventory header actions: {got_buttons}"
    else:
        assert any(name.startswith("button") for name in boxes), boxes.keys()

    for name, b in {**boxes, "caption": got["caption"], "search": got["search"]}.items():
        assert b["x"] >= 0 and b["x"] + b["width"] <= width + 0.5, f"{name} off screen: {b}"
    names = sorted(boxes)
    for i, a in enumerate(names):
        for other in names[i + 1:]:
            assert not _overlap(boxes[a], boxes[other]), f"{a} overlaps {other}: {boxes[a]} {boxes[other]}"
    whole, filters = got["whole"], got["filters"]
    assert whole["y"] + whole["height"] <= filters["y"] + 0.5, f"header runs into the filters: {whole} {filters}"

    cap, search = got["caption"], got["search"]
    assert search["width"] >= 200, f"search box too narrow to type in: {search}"
    assert 0 <= search["y"] - (cap["y"] + cap["height"]) <= 6, f"caption not directly above the box: {cap} {search}"
    assert cap["x"] < search["x"] + search["width"] and search["x"] < cap["x"] + cap["width"]
    if path == "/inventory":
        help_button = got["help"]
        assert search["x"] <= help_button["x"]
        assert help_button["x"] + help_button["width"] <= search["x"] + search["width"]

    fit = page.locator(".list-filters #search-input").evaluate(_PLACEHOLDER_FIT_JS)
    if path == "/inventory" and width == 390:
        assert search["width"] >= got["filters_room"] - 1, (
            f"search not full width: {search['width']} of {got['filters_room']}"
        )
        if got["reset"]:
            assert got["reset"]["y"] >= search["y"] + search["height"] - 0.5, (
                f"reset did not wrap below search: {got['reset']} {search}"
            )
        assert fit["need"] <= fit["have"] + 1, f"placeholder '{fit['text']}' is cut: {fit}"
    else:
        # The panel's field is narrower than the header's full-width phone box, so a long placeholder
        # (German on a phone) ends in a visible ellipsis rather than being cut.
        assert fit["need"] <= fit["have"] + 1 or fit["overflow"] == "ellipsis", fit


@pytest.mark.parametrize("lang", ["en", "de"])
def test_every_type_tab_can_be_scrolled_into_view(page: Page, fresh_company, ui_server, lang):
    _open(page, ui_server, lang, 390)
    strip = page.locator("#inventory-type-tabs")
    tabs = strip.locator(".category-tab")
    assert tabs.count() >= 3
    clipped = strip.evaluate("el => el.scrollWidth > el.clientWidth")
    if clipped:
        overflow = strip.evaluate("el => getComputedStyle(el).overflowX")
        assert overflow in ("auto", "scroll"), f"tabs are cut off and the strip does not scroll ({overflow})"
    for i in range(tabs.count()):
        tabs.nth(i).scroll_into_view_if_needed()
        s, b = strip.bounding_box(), tabs.nth(i).bounding_box()
        name = tabs.nth(i).inner_text()
        assert b["x"] >= s["x"] - 0.5 and b["x"] + b["width"] <= s["x"] + s["width"] + 0.5, \
            f"tab {name!r} cannot be brought fully into view: tab {b}, strip {s}"
        assert b["x"] >= 0 and b["x"] + b["width"] <= 390.5, f"tab {name!r} off screen: {b}"
