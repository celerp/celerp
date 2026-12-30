# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-045: opening an edit cell on Company Details (a dropdown, a date, plain text) does not move
the rows below it, and its Save and Cancel stay reachable."""
import pytest

pytestmark = pytest.mark.browser

_ROWS_JS = "[...document.querySelectorAll('main tr')].map(e => Math.round(e.getBoundingClientRect().y))"


def _settle(page) -> None:
    """Wait until the page is loaded, no htmx request is in flight (a lazy section or the editor
    itself can still be arriving and move the rows) and the layout has been painted. Network idle
    is no use: the page keeps a live event stream open."""
    page.wait_for_function("() => document.readyState === 'complete' && !document.querySelector('.htmx-request')")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _same(a, b) -> bool:
    """Row tops match to the pixel the editor's border can add."""
    return len(a) == len(b) and all(abs(x - y) <= 1 for x, y in zip(a, b))


@pytest.mark.parametrize("label", ["Timezone", "Currency", "Fiscal year start", "Business type", "Phone"])
@pytest.mark.parametrize("width", [1280, 390])
def test_editing_a_company_field_does_not_push_the_rows_below(page, ui_server, label, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/finance/company-details", wait_until="load")
    row = page.locator(f"tr:has(> :first-child:text-is('{label}'))")
    row.wait_for()
    _settle(page)
    before = page.evaluate(_ROWS_JS)
    row.locator("td").last.dblclick()
    page.wait_for_selector("td.cell--editing .cell-edit-actions")
    _settle(page)
    after = page.evaluate(_ROWS_JS)
    assert _same(after, before), [(a, b) for a, b in zip(before, after) if a != b][:5]
    save = page.locator("td.cell--editing .cell-edit-actions .btn--primary")
    cancel = page.locator("td.cell--editing .cell-edit-actions .btn--secondary")
    assert save.is_visible() and cancel.is_visible()
    box = save.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    cancel.click()
    page.wait_for_selector("td.cell--editing", state="detached")
    _settle(page)
    assert _same(page.evaluate(_ROWS_JS), before)



# Where a user clicks to press the element: its centre, after scrolling the WINDOW to it. None when
# that point is off screen or another element is on top there. Playwright's own scrolling (and
# scrollIntoView) would also scroll a card that clips with overflow: hidden, which a user cannot
# do, so it would find a cut-off button and pass; this does not.
_USER_POINT_JS = """(el) => {
  let r = el.getBoundingClientRect();
  window.scrollBy(0, r.top + r.height / 2 - innerHeight / 2);
  r = el.getBoundingClientRect();
  const x = r.left + r.width / 2, y = r.top + r.height / 2, hit = document.elementFromPoint(x, y);
  return r.width > 0 && x >= 0 && y >= 0 && x <= innerWidth && y <= innerHeight && hit && el.contains(hit)
    ? {x, y} : null;
}"""


def _user_click(page, locator) -> None:
    point = locator.evaluate(_USER_POINT_JS)
    assert point, "the button is cut off or covered where a user would click it"
    page.mouse.click(point["x"], point["y"])


@pytest.mark.parametrize("width", [1280, 390])
def test_save_under_a_cards_last_row_can_be_clicked(page, fresh_company, ui_server, width):
    """Currency is the last row of a contact's Contact Info card: its Save is not cut off by the
    card, and clicking it where a user would saves."""
    r = fresh_company.post("/crm/contacts", json={"name": "Last Row Co"})
    assert r.status_code in (200, 201), r.text
    cid = r.json()["id"]
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/contacts/{cid}", wait_until="load")
    card = page.locator("#contact-info-card")
    assert card.locator("tr").last.locator("td").first.inner_text().strip() == "Currency"
    card.locator("td[hx-get$='/field/currency/edit']").click()
    save = card.locator("td.cell--editing .cell-edit-actions .btn--primary")
    save.wait_for()
    card.locator("td.cell--editing .combobox-input").fill("EUR")
    card.locator("td.cell--editing .combobox-option[data-value='EUR']").click()
    _user_click(page, save)
    page.wait_for_selector("#contact-info-card td.cell--editing", state="detached")
    assert fresh_company.get(f"/crm/contacts/{cid}").json().get("currency") == "EUR"


@pytest.mark.parametrize("width", [1280, 390])
def test_business_type_save_and_cancel_can_be_clicked(page, ui_server, width):
    """Business type is the last row of Company Details' settings card: Save and Cancel are on
    screen and not covered. Cancel is clicked for real; saving a business type changes modules."""
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{ui_server}/finance/company-details", wait_until="load")
    row = page.locator("tr:has(> :first-child:text-is('Business type'))")
    assert row.locator("xpath=following-sibling::tr").count() == 0, "Business type is no longer a last row"
    row.locator("td").last.dblclick()
    save = page.locator("td.cell--editing .cell-edit-actions .btn--primary")
    cancel = page.locator("td.cell--editing .cell-edit-actions .btn--secondary")
    save.wait_for()
    assert save.evaluate(_USER_POINT_JS), "Save is cut off or covered"
    _user_click(page, cancel)
    page.wait_for_selector("td.cell--editing", state="detached")
