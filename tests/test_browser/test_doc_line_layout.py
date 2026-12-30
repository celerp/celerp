# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The line table of every document keeps its columns whatever else the page does: a tab
opened before a reload does not collapse it when the reader comes back to Items."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser

WIDTHS = ("() => Object.fromEntries([...document.querySelectorAll('table.doc-lines thead th')]"
          ".map(h => [(h.className.match(/col-[a-z-]+/) || [''])[0], Math.round(h.getBoundingClientRect().width)]))")


def _item(api, quantity: float = 5, category: str = "Electronics", sell_by: str = "piece") -> tuple[str, str]:
    tag = uuid.uuid4().hex[:6].upper()
    sku = f"DEMO-F&B-{tag[:3]}"  # as long as the demo SKUs, DEMO-F&B-005
    r = api.post("/items", json={"status": "available", "sku": sku, "name": f"[DEMO] Line layout {tag}",
                                 "sell_by": sell_by, "quantity": quantity, "category": category})
    assert r.status_code in {200, 201}, r.text
    return sku, r.json()["id"]


def _doc(api, doc_type: str, item: tuple[str, str], finalize: bool = False, **line) -> str:
    sku, item_id = item
    r = api.post("/docs", json={"doc_type": doc_type, "status": "draft", "line_items": [
        {"item_id": item_id, "sku": sku, "description": "[DEMO] Coconut Water 330ml", "quantity": 1, "unit_price": 3.5,
         **line}]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    if finalize:
        assert api.post(f"/docs/{doc_id}/finalize").status_code == 200
    return doc_id


def _open(page, ui_server, doc_id: str, width: int = 1470) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    page.wait_for_selector("table.doc-lines thead th.col-desc", timeout=8000)
    page.wait_for_timeout(300)


def test_the_line_table_keeps_its_widths_after_another_tab_was_open(page, ui_server, api):
    doc_id = _doc(api, "invoice", _item(api), finalize=True)
    _open(page, ui_server, doc_id)
    before = page.evaluate(WIDTHS)
    page.locator("#dv-tab-gl").click()
    # The page remembers the tab: it opens on GL impact after a reload, the lines hidden. A long
    # page is still loading when the first frame is drawn; hold frames until it has loaded, as
    # on such a page, so the lines are measured where they are hidden.
    page.add_init_script("""(() => { const raf = window.requestAnimationFrame.bind(window);
        window.requestAnimationFrame = cb => raf(() => document.readyState === 'loading'
            ? document.addEventListener('DOMContentLoaded', () => raf(cb)) : cb()); })();""")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(300)
    page.locator("#dv-tab-items").click()
    page.wait_for_timeout(300)
    after = page.evaluate(WIDTHS)
    assert after == before


# The text a select or input shows fits inside it: its width, measured in its own font, plus
# the room its arrow or padding takes, is no wider than the field.
FITS = """(sel) => [...document.querySelectorAll(sel)].map(el => {
    const cs = getComputedStyle(el); const c = document.createElement('canvas').getContext('2d');
    c.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    const text = el.tagName === 'SELECT' ? (el.selectedOptions[0] || {}).text || '' : (el.value || el.textContent || '').trim();
    const room = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight) + parseFloat(cs.borderLeftWidth) * 2
               + (el.tagName === 'SELECT' ? 18 : 0);
    return {text, need: Math.ceil(c.measureText(text).width + room), has: Math.floor(el.getBoundingClientRect().width)};
})"""


def _fits(page, sel: str) -> None:
    for f in page.evaluate(FITS, sel):
        assert f["need"] <= f["has"] + 1, f"{sel} cuts {f['text']!r}: needs {f['need']}px, has {f['has']}px"


def _whole(page, sel: str) -> None:
    """A text cell shows its whole text: nothing is cut to an ellipsis."""
    cut = page.evaluate("(s) => [...document.querySelectorAll(s)].filter(e => e.scrollWidth > e.clientWidth)"
                        ".map(e => e.textContent)", sel)
    assert page.locator(sel).count() and not cut, f"{sel} cuts {cut}"


@pytest.mark.parametrize("width", [1470, 1280])
def test_an_invoice_line_keeps_its_columns_from_draft_to_issued(page, ui_server, api, width):
    item = _item(api)
    draft, issued = _doc(api, "invoice", item), _doc(api, "invoice", item, finalize=True)
    _open(page, ui_server, draft, width)
    edit = page.evaluate(WIDTHS)
    _fits(page, '#line-body [data-name="sku"]')
    # A line's fields sit inside the row: no taller than the header, with the page's quiet border.
    field = page.evaluate("""() => { const i = document.querySelector('#line-body [data-name="quantity"]');
        const cs = getComputedStyle(i); return {h: i.getBoundingClientRect().height, border: cs.borderTopColor,
        th: document.querySelector('table.doc-lines thead th.col-qty').getBoundingClientRect().height}; }""")
    assert field["h"] <= 28 and field["h"] < field["th"], field
    assert field["border"] != "rgb(14, 165, 122)", "a line field wears the heavy accent border at rest"
    _open(page, ui_server, issued, width)
    view = page.evaluate(WIDTHS)
    _whole(page, "#fin-lines-body .col-sku .li-ident-view > span")
    assert view == edit


@pytest.mark.parametrize("width", [1470, 1280])
def test_a_purchase_line_shows_its_sku_category_and_type_whole(page, ui_server, api, width):
    item = _item(api, sell_by="gram")
    # A weighed quantity shows whole in its field.
    draft = _doc(api, "purchase_order", item, category="Electronics", receive_as="stock", quantity=12345.67)
    issued = _doc(api, "bill", item, finalize=True)
    _open(page, ui_server, draft, width)
    edit = page.evaluate(WIDTHS)
    _fits(page, '#line-body [data-name="sku"]')
    _fits(page, '#line-body [data-name="quantity"]')
    _fits(page, '#line-body select[data-name="category"]')
    _fits(page, '#line-body .col-type select')
    # The description takes what the other columns leave (a purchase line has the most columns).
    assert edit["col-desc"] >= (116 if width >= 1440 else 60), edit
    _open(page, ui_server, issued, width)
    view = page.evaluate(WIDTHS)
    _whole(page, "#fin-lines-body .col-sku .li-ident-view > span")
    # The description takes what is left, and an issued line folds its unit into the quantity.
    shared = (set(edit) & set(view)) - {"col-desc", "col-qty"}
    assert {k: view[k] for k in shared} == {k: edit[k] for k in shared}


TABLE_TOP = "() => document.querySelector('table.doc-lines').getBoundingClientRect().top + scrollY"
# The select-all box's middle against the middle of a header's text.
CHECKBOX_OFFSET = """() => { const box = document.getElementById('li-select-all').getBoundingClientRect();
    const th = document.querySelector('table.doc-lines thead th.col-sku'); const r = document.createRange();
    r.selectNodeContents(th.firstChild); const text = r.getBoundingClientRect();
    return (box.top + box.height / 2) - (text.top + text.height / 2); }"""


@pytest.mark.parametrize("issued", [False, True])
def test_selecting_a_line_does_not_move_the_table(page, ui_server, api, issued):
    doc_id = _doc(api, "invoice", _item(api), finalize=issued)
    _open(page, ui_server, doc_id)
    assert abs(page.evaluate(CHECKBOX_OFFSET)) <= 2
    top = page.evaluate(TABLE_TOP)
    page.locator("table.doc-lines tbody .li-select").first.check()
    page.wait_for_selector("#li-bulk-toolbar", state="visible")
    assert page.evaluate(TABLE_TOP) == top
    # The bar leaves the select-all box where it is, to clear the selection with.
    assert page.locator("#li-select-all").is_visible()
    box = page.locator("#li-select-all").bounding_box()
    hit = page.evaluate("([x, y]) => document.elementFromPoint(x, y).id", [box["x"] + box["width"] / 2,
                                                                        box["y"] + box["height"] / 2])
    assert hit == "li-select-all"
    assert abs(page.evaluate(CHECKBOX_OFFSET)) <= 2
