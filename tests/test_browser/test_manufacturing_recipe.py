# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test + screenshot capture for the item Manufacturing (recipe) tab.

The recipe behaves like every other celerp table: a ghost add-row commits real rows,
values are double-click-to-edit cells, and every change persists immediately.
Screenshots go to context/reviews/phase1/ for the professionalism review.
"""
from __future__ import annotations

from pathlib import Path
from tempfile import gettempdir

import pytest
from playwright.sync_api import expect

from .inline_edit import cancel_editor, set_cell, settled

pytestmark = pytest.mark.browser

SCOPE = "#recipe-section"
SHOTS = Path(gettempdir()) / "celerp-inventory-batch06"


@pytest.fixture(scope="module")
def recipe_item(api):
    """A priced raw component and a finished good; returns (fg_id, raw_sku)."""
    raw = api.post("/items", json={"sku": "GOLD-1G", "name": "Gold 1g", "quantity": 100, "sell_by": "gram",
                                   "cost_total": 8000, "inventory_type": "component"})
    assert raw.status_code == 200, raw.text
    fg = api.post("/items", json={"sku": "RING-18K", "name": "18K Ring", "quantity": 0, "sell_by": "piece"})
    assert fg.status_code == 200, fg.text
    return fg.json()["id"], "GOLD-1G"


def _open_tab(page, ui_server, item_id):
    page.goto(f"{ui_server}/inventory/{item_id}?tab=manufacturing", wait_until="domcontentloaded")
    page.wait_for_selector("#recipe-form", timeout=10000)


def _ghost_pick(page, sku):
    """Pick a SKU in the ghost add-row combobox; commits a real component row."""
    box = page.locator(".recipe-add-row .combobox-input").first
    box.click()
    box.fill(sku)
    page.wait_for_selector(".combobox-list.open", timeout=3000)
    opt = page.locator(".combobox-list.open .combobox-option:not(.combobox-option--empty):visible").first
    opt.wait_for(state="visible", timeout=3000)
    opt.click()


def _set_cell(page, data_col, value, **kw):
    """Edit a recipe value the system-standard way: double-click, type, Enter.

    Text cells show what was typed, so they confirm the saved value by default;
    a select renders a label instead and passes confirm=False.
    """
    kw.setdefault("confirm", True)
    return set_cell(page, data_col, value, scope=SCOPE, **kw)


def test_recipe_tab_flow_with_screenshots(page, ui_server, api, recipe_item):
    SHOTS.mkdir(parents=True, exist_ok=True)
    item_id, raw_sku = recipe_item
    page.set_viewport_size({"width": 1440, "height": 1000})

    _open_tab(page, ui_server, item_id)
    page.screenshot(path=str(SHOTS / "01-empty.png"), full_page=True)

    # Ghost add-row commits a real, persisted component (qty defaults to 1).
    _ghost_pick(page, raw_sku)
    page.wait_for_selector('td[data-col="recipe__components__0__quantity"]', timeout=8000)
    _set_cell(page, "recipe__components__0__quantity", "5")
    page.wait_for_selector("#recipe-cost-card:has-text('400')", timeout=8000)

    # Materials row shows the catalog unit cost (80) and extended cost (400), both read-only,
    # and the Materials section header carries the section total (400). (Items #2 + #4.)
    mat_row = page.locator('td[data-col="recipe__components__0__quantity"]').locator("xpath=..")
    row_text = mat_row.inner_text()
    assert "80" in row_text and "400" in row_text
    mat_head = page.locator(".doc-section:has-text('Materials') .recipe-section-total").first
    assert "400" in mat_head.inner_text()
    # The unit cost is not editable here (no edit_url / dblclick handler on those cells).
    assert page.locator('td[data-col="recipe__components__0__unit_cost"]').count() == 0

    # Labor: fill the whole add-row (operation + hours + rate), then "+ Add" commits it at once.
    page.fill("input[name=labor_new_op]", "Setting")
    page.fill("input[name=labor_new_hours]", "2")
    page.fill("input[name=labor_new_rate]", "50")
    page.locator("tr.recipe-add-row:has(input[name=labor_new_op]) button.recipe-add-btn").click()
    page.wait_for_selector('td[data-col="recipe__labor__0__rate"]', timeout=8000)

    # Overhead: same one-step add.
    page.fill("input[name=oh_new_desc]", "Polishing & box")
    page.fill("input[name=oh_new_amount]", "15")
    page.locator("tr.recipe-add-row:has(input[name=oh_new_desc]) button.recipe-add-btn").click()
    page.wait_for_selector('td[data-col="recipe__overhead__0__amount"]', timeout=8000)
    page.screenshot(path=str(SHOTS / "02-filled.png"), full_page=True)

    # 5*80 materials + 100 labor + 15 overhead = 515, all persisted automatically.
    page.wait_for_selector("#recipe-cost-card:has-text('515')", timeout=8000)
    page.screenshot(path=str(SHOTS / "03-saved.png"), full_page=True)
    assert api.get(f"/items/{item_id}").json()["recipe"]["unit_cost"] == 515.0

    # No Save button anywhere; Clear remains (GDR 2a).
    assert page.locator("button:has-text('Save recipe')").count() == 0
    assert page.locator(".clear-recipe-wrap > button").count() == 1

    # Progress survives navigation: leave the tab and come back.
    page.goto(f"{ui_server}/inventory/{item_id}?tab=details", wait_until="domcontentloaded")
    _open_tab(page, ui_server, item_id)
    page.wait_for_selector("#recipe-cost-card:has-text('515')", timeout=8000)
    assert page.locator('td[data-col="recipe__components__0__quantity"]').inner_text().strip() == "5"


def test_fixed_labor_derived_unit_and_add_new_option(page, ui_server, api):
    """Fixed labor, unit derived from the component's sell unit, and the add-new option."""
    api.post("/items", json={"sku": "FL-GOLD", "name": "Gold", "quantity": 100, "sell_by": "gram",
                             "cost_total": 1000, "inventory_type": "component"})  # unit 10
    fg = api.post("/items", json={"sku": "FL-FG", "name": "FG", "quantity": 0, "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    _open_tab(page, ui_server, fg)

    # Pinned action options live inside THIS picker: scope toggle + add-new. They survive typing.
    box = page.locator(".recipe-add-row .combobox-input").first
    box.click()
    page.wait_for_selector(".combobox-list.open", timeout=3000)
    assert page.locator(".combobox-list.open .combobox-option--new:has-text('Add new component')").count() == 1
    assert page.locator(".combobox-list.open .combobox-option--pinned:has-text('Search all items')").count() == 1
    box.fill("zzz-no-match")
    assert page.locator(".combobox-list.open .combobox-option--pinned:has-text('Search all items')").is_visible()
    box.fill("")

    _ghost_pick(page, "FL-GOLD")
    page.wait_for_selector('td[data-col="recipe__components__0__quantity"]', timeout=8000)
    _set_cell(page, "recipe__components__0__quantity", "2")
    # Let the quantity autosave's section re-render land before typing into the labor
    # add-row: on a loaded runner the swap can arrive mid-typing and wipe the operation
    # field (the same settle-wait every other _set_cell in this file uses). 2 x 10 = 20.
    page.wait_for_selector("#recipe-cost-card:has-text('20')", timeout=8000)
    # Unit comes from the component's sell unit; there is no unit input anywhere.
    assert "gram" in page.locator(".comp-unit-cell").first.inner_text()
    assert page.locator("input[name=comp_unit_0]").count() == 0

    # Fixed labor: choose Fixed + amount right in the add-row, then + Add — all in one step.
    page.fill("input[name=labor_new_op]", "Bench fee")
    page.select_option("select[name=labor_new_kind]", "fixed")
    page.fill("input[name=labor_new_amount]", "30")
    page.locator("tr.recipe-add-row:has(input[name=labor_new_op]) button.recipe-add-btn").click()
    page.wait_for_selector('td[data-col="recipe__labor__0__kind"]:has-text("Fixed")', timeout=8000)

    # 2 * 10 materials + 30 fixed labor = 50, persisted automatically.
    page.wait_for_selector("#recipe-cost-card:has-text('50')", timeout=8000)
    got = api.get(f"/items/{fg}").json()["recipe"]
    assert got["unit_cost"] == 50.0
    assert got["components"][0]["unit"] == "gram"
    assert got["labor"][0]["kind"] == "fixed"


def test_labor_type_toggles_applicable_fields(page, ui_server, api):
    """Switching the labor Type (Hourly/Daily <-> Fixed) updates which fields apply, in the
    add-row and in a committed row, and the Total column always shows a value."""
    api.post("/items", json={"sku": "LT-GOLD", "name": "Gold", "quantity": 1, "sell_by": "gram",
                             "cost_total": 100, "inventory_type": "component"})  # unit 100
    fg = api.post("/items", json={"sku": "LT-FG", "name": "FG", "quantity": 0, "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    _open_tab(page, ui_server, fg)
    _ghost_pick(page, "LT-GOLD")  # a component so the item is manufacturable
    page.wait_for_selector('td[data-col="recipe__components__0__quantity"]', timeout=8000)

    # The Type dropdown offers Hourly, Daily and Fixed.
    assert page.locator("select[name=labor_new_kind] option").count() == 3
    hours = page.locator("input[name=labor_new_hours]")
    rate = page.locator("input[name=labor_new_rate]")
    amount = page.locator("input[name=labor_new_amount]")
    # Default Hourly: Qty/Rate editable; Total is a read-only computed preview.
    assert hours.is_editable() and not amount.is_editable()
    # Total previews Qty x Rate live, before clicking + Add.
    hours.fill("2")
    rate.fill("30")
    assert page.locator("output[name=labor_new_total]").inner_text() == "60.00"
    assert page.locator("output[name=labor_new_total]").evaluate("el => el.tabIndex") == -1
    total = page.locator("output[name=labor_new_total]")
    total.focus()
    expect(total).not_to_be_focused()
    # Daily behaves like Hourly (still rate-based, Total stays the computed preview).
    page.select_option("select[name=labor_new_kind]", "daily")
    assert hours.is_editable() and not amount.is_editable()
    # Fixed flips it: Qty/Rate lock AND clear (no stale greyed values); Total becomes editable.
    page.select_option("select[name=labor_new_kind]", "fixed")
    assert not hours.is_editable() and amount.is_editable()
    assert hours.input_value() == "" and rate.input_value() == ""

    # Commit an Hourly line; its Total cell shows Qty x Rate (read-only, never "--").
    page.select_option("select[name=labor_new_kind]", "hourly")
    page.fill("input[name=labor_new_op]", "Cutting")
    page.fill("input[name=labor_new_hours]", "2")
    page.fill("input[name=labor_new_rate]", "30")
    page.locator("tr.recipe-add-row:has(input[name=labor_new_op]) button.recipe-add-btn").click()
    page.wait_for_selector('td[data-col="recipe__labor__0__rate"]', timeout=8000)
    row = page.locator('tr:has(td[data-col="recipe__labor__0__rate"])')
    assert page.locator('td[data-col="recipe__labor__0__amount"]').count() == 0  # Total is computed, not editable
    assert "60" in row.inner_text()                       # 2 x 30 shown in the Total column
    assert row.locator("td.recipe-cell--na").count() == 0  # rate-based rows hide nothing

    # Switch the committed row's Type to Fixed -> Qty/Rate dim, Total becomes the editable amount.
    _set_cell(page, "recipe__labor__0__kind", "fixed", kind="select", confirm=False)
    page.wait_for_selector('td[data-col="recipe__labor__0__amount"]', timeout=8000)
    assert page.locator('td[data-col="recipe__labor__0__hours"]').count() == 0  # Qty now dimmed N/A
    assert page.locator('tr:has(td[data-col="recipe__labor__0__amount"]) td.recipe-cell--na').count() == 2
    _set_cell(page, "recipe__labor__0__amount", "40")
    page.wait_for_selector("#recipe-cost-card:has-text('140')", timeout=8000)  # 100 materials + 40 fixed
    got = api.get(f"/items/{fg}").json()["recipe"]
    assert got["labor"][0]["kind"] == "fixed" and got["labor"][0]["amount"] == 40.0


def test_same_component_can_be_added_twice(page, ui_server, api):
    """A process recipe can use the same ingredient in more than one step (e.g. water
    added in two stages of bread dough), so a BOM must allow an ingredient more than once:
    the picker keeps offering an already-added ingredient, and each added line is
    independent and its cost counts on its own."""
    raw_id = api.post("/items", json={"sku": "DUP-WATER", "name": "Water", "quantity": 100,
                                      "sell_by": "gram", "cost_total": 1000,
                                      "inventory_type": "component"}).json()["id"]  # unit 10
    fg = api.post("/items", json={"sku": "DUP-BREAD", "name": "Bread", "quantity": 0,
                                  "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    _open_tab(page, ui_server, fg)

    # Step 1's water.
    _ghost_pick(page, "DUP-WATER")
    page.wait_for_selector('td[data-col="recipe__components__0__quantity"]', timeout=8000)
    _set_cell(page, "recipe__components__0__quantity", "2")
    page.wait_for_selector("#recipe-cost-card:has-text('20')", timeout=8000)

    # The picker must still offer the same ingredient so it can be used in a second step.
    box = page.locator(".recipe-add-row .combobox-input").first
    box.click()
    box.fill("DUP-WATER")
    page.wait_for_selector(".combobox-list.open", timeout=3000)
    offered = page.locator(".combobox-list.open .combobox-option:not(.combobox-option--empty)"
                           ":not(.combobox-option--pinned):not(.combobox-option--new):visible")
    assert offered.count() >= 1, "an already-added ingredient is not offered again, so it cannot be used in a second step"

    # Step 2's water: add the same ingredient a second time.
    _ghost_pick(page, "DUP-WATER")
    page.wait_for_selector('td[data-col="recipe__components__1__quantity"]', timeout=8000)
    _set_cell(page, "recipe__components__1__quantity", "3")
    page.wait_for_selector("#recipe-cost-card:has-text('50')", timeout=8000)  # 2x10 + 3x10, each line counts

    got = api.get(f"/items/{fg}").json()["recipe"]
    comps = got["components"]
    assert len(comps) == 2, f"the same ingredient was not added twice: {comps!r}"
    assert all(c["item_id"] == raw_id for c in comps), f"both lines should be the same ingredient: {comps!r}"
    assert got["unit_cost"] == 50.0  # both lines' costs count independently


def test_add_row_validation_flashes_empty_required_field(page, ui_server, api):
    """Clicking + Add with no operation/description flashes the field red (no silent failure)."""
    fg = api.post("/items", json={"sku": "AV-FG", "name": "FG", "quantity": 0, "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    _open_tab(page, ui_server, fg)

    # Labor: + Add with an empty operation flashes the field and adds nothing.
    page.fill("input[name=labor_new_hours]", "2")
    page.fill("input[name=labor_new_rate]", "10")
    page.locator("tr.recipe-add-row:has(input[name=labor_new_op]) button.recipe-add-btn").click()
    page.wait_for_selector("input[name=labor_new_op].field-flash-error", timeout=3000)
    assert (api.get(f"/items/{fg}").json().get("recipe") or {}).get("labor", []) == []

    # Overhead: same guard on the description field.
    page.fill("input[name=oh_new_amount]", "5")
    page.locator("tr.recipe-add-row:has(input[name=oh_new_desc]) button.recipe-add-btn").click()
    page.wait_for_selector("input[name=oh_new_desc].field-flash-error", timeout=3000)
    assert (api.get(f"/items/{fg}").json().get("recipe") or {}).get("overhead", []) == []


def test_recipe_quantities_must_be_more_than_nothing(page, ui_server, api):
    """A component used at zero, or an output of zero per batch, is refused with a message
    saying why, and the saved recipe is left as it was."""
    api.post("/items", json={"sku": "PQ-GOLD", "name": "Gold", "quantity": 10, "sell_by": "gram",
                             "cost_total": 100, "inventory_type": "component"})
    fg = api.post("/items", json={"sku": "PQ-FG", "name": "FG", "quantity": 0, "sell_by": "piece"}).json()["id"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    _open_tab(page, ui_server, fg)
    _ghost_pick(page, "PQ-GOLD")
    cell = 'td[data-col="recipe__components__0__quantity"]'
    page.wait_for_selector(cell, timeout=8000)

    # The editor stays open on a refusal, so this edit is driven directly, not via set_cell.
    settled(page, SCOPE)
    page.dblclick(f"{SCOPE} {cell}")
    editor = page.locator(f"{SCOPE} input[name=value]").last
    editor.wait_for(state="visible", timeout=4000)
    editor.fill("0")
    editor.press("Enter")
    # A refused edit swaps in the editor cell, which carries the field on its input.
    page.wait_for_selector(f'{SCOPE} td.cell--error[title*="greater than zero"]'
                           ':has(input[hx-patch$="recipe__components__0__quantity"])', timeout=8000)
    cancel_editor(page, SCOPE)

    page.fill("#output_qty", "0")
    page.locator("#output_qty").dispatch_event("change")
    page.wait_for_selector("#recipe-save-status.error:has-text('greater than zero')", timeout=8000)

    got = api.get(f"/items/{fg}").json()["recipe"]
    assert got["output_qty"] == 1 and got["components"][0]["quantity"] == 1


# Every recipe card whose Save button sits outside the card: [card title, right edge of card,
# right edge of Save]. On a laptop Save shows without scrolling; a table wider than a phone
# scrolls inside its card, so there Save is scrolled to first and must then be in the card.
_SAVE_OUTSIDE_JS = """(scroll) => [...document.querySelectorAll('#recipe-form .recipe-block')]
  .map(card => [card, card.querySelector('.recipe-add-btn')])
  .filter(([card, save]) => save && (scroll && save.scrollIntoView({block: 'nearest', inline: 'nearest'}),
                                     save.getBoundingClientRect().right > card.getBoundingClientRect().right + 0.5))
  .map(([card, save]) => [card.querySelector('.section-title')?.textContent.trim(),
                          Math.round(card.getBoundingClientRect().right), Math.round(save.getBoundingClientRect().right)])"""


@pytest.mark.parametrize("lang", ["en", "de"])
@pytest.mark.parametrize("width", [1280, 390])
def test_every_recipe_card_keeps_its_save_button_inside(page, ui_server, api, recipe_item, width, lang):
    fg_id, _ = recipe_item
    host = ui_server.split("//", 1)[1].split(":", 1)[0]
    page.context.add_cookies([{"name": "celerp_lang", "value": lang, "domain": host, "path": "/"}])
    try:
        page.set_viewport_size({"width": width, "height": 900})
        _open_tab(page, ui_server, fg_id)
        page.wait_for_selector(".recipe-add-btn", timeout=5000)
        outside = page.evaluate(_SAVE_OUTSIDE_JS, width < 900)
    finally:
        page.context.clear_cookies(name="celerp_lang")
    assert not outside, f"at {width}px ({lang}) Save sits outside its card: {outside}"


def test_searching_all_items_keeps_the_typed_text(page, ui_server, api, recipe_item):
    """Widening the component search to all items searches them for the text already typed."""
    fg_id, _raw_sku = recipe_item
    made = api.post("/items", json={"sku": "PLAIN-BOX", "name": "Gift box", "quantity": 5, "sell_by": "piece"})
    assert made.status_code == 200, made.text
    _open_tab(page, ui_server, fg_id)
    box = page.locator(".recipe-add-row:has([data-name=comp_new]) .combobox-input")
    box.click()
    box.fill("PLAIN-B")
    page.locator('.combobox-list.open .combobox-option[data-value="__scope__all"]').click()
    found = page.locator(".combobox-list.open .combobox-option:not(.combobox-option--pinned):visible")
    expect(found).to_have_text(["PLAIN-BOX - Gift box"])
    expect(box).to_have_value("PLAIN-B")
