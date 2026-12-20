# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The item page: name, status and actions in one header, six key facts under it, cards that fold
their empty fields away, and the tabs Details, Pricing, Files and History."""
from __future__ import annotations

import uuid

import pytest

from .conftest import answer_in_app
from .inline_edit import set_cell

pytestmark = pytest.mark.browser


@pytest.fixture
def item(api):
    sku = f"GI-{uuid.uuid4().hex[:6].upper()}"
    r = api.post("/items", json={"sku": sku, "name": f"Gap item {sku}", "quantity": 12, "sell_by": "piece", "status": "available",
                                 "allow_splitting": True, "category": "Gap goods", "retail_price": 70, "cost_price": 25})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _open(page, ui_server, item, width=1280, height=800):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{ui_server}/inventory/{item}", wait_until="load")


def _menu(page, name):
    return page.locator("#item-advanced-panel > details.doc-more", has=page.locator("summary", has_text=name))


@pytest.mark.parametrize("width", [1280, 1470])
def test_header_holds_the_name_the_status_and_every_action_on_one_line(page, ui_server, item, width):
    _open(page, ui_server, item, width)
    header = page.locator(".page-header")
    assert header.locator("h1").inner_text().startswith("Gap item")
    assert header.locator("h1 .status-chip").inner_text().lower() == "available"
    assert [s.strip() for s in header.locator("#item-advanced-panel > details > summary").all_inner_texts()] == ["Split", "Duplicate", "More"]
    # Breadcrumbs are the way back, and nothing repeats the actions further down.
    assert page.get_by_text("Back to inventory").count() == 0
    assert page.locator(".breadcrumbs a[href='/inventory']").count() == 1
    assert page.locator("#item-advanced-panel").count() == 1
    tops = page.evaluate("""() => [...document.querySelectorAll('.page-header summary, .page-header .btn')]
      .filter(e => e.checkVisibility() && !e.closest('.doc-more-menu')).map(e => { const b = e.getBoundingClientRect(); return (b.top + b.bottom) / 2 })""")
    assert len(tops) >= 5 and max(tops) - min(tops) <= 2, tops


def test_six_key_facts_follow_a_saved_field(page, ui_server, api, item):
    _open(page, ui_server, item)
    facts = page.locator("#item-summary .doc-summary-fact")
    assert facts.count() == 6
    assert "12" in facts.first.inner_text() and "70" in facts.last.inner_text()
    with page.expect_response(lambda r: r.url.endswith("/summary-strip")):
        set_cell(page, "name", f"Renamed {item[-4:]}", scope=".doc-section")
    with page.expect_response(lambda r: r.url.endswith("/summary-strip")):
        api.patch(f"/items/{item}", json={"fields_changed": {"category": {"old": "Gap goods", "new": "Other goods"}}})
        set_cell(page, "name", f"Renamed again {item[-4:]}", scope=".doc-section")
    page.wait_for_function("document.querySelector('#item-summary').textContent.includes('Other goods')")


def test_each_menu_opens_alone_and_stays_inside_the_window(page, ui_server, item):
    _open(page, ui_server, item)
    for name, inside in (("Split", ".split-mode"), ("Duplicate", "form"), ("More", "form[hx-post$='/archive']")):
        menu = _menu(page, name)
        menu.locator("summary").first.focus()
        page.keyboard.press("Enter")
        menu.locator(inside).first.wait_for(state="visible")
        assert page.locator("#item-advanced-panel > details[open]").count() == 1
        box = menu.locator(".doc-more-menu").bounding_box()
        assert box["x"] >= 240 and box["x"] + box["width"] <= 1280, (name, box)
        page.keyboard.press("Escape")
        menu.locator(".doc-more-menu").wait_for(state="hidden")
        assert page.evaluate("document.activeElement.tagName") == "SUMMARY"


def test_nothing_but_dispose_and_delete_is_red(page, ui_server, item):
    _open(page, ui_server, item)
    for label in page.locator(".btn--danger").all_text_contents():
        assert label.strip() in ("Dispose", "Delete"), label


def test_a_confirmed_action_from_the_menu_still_works(page, ui_server, api, item):
    _open(page, ui_server, item)
    _menu(page, "More").locator("summary").first.click()
    page.locator(f"form[hx-post='/api/items/{item}/archive'] button").click()
    # The question opens over the menu, which waits behind it.
    answer_in_app(page, False)
    assert api.get(f"/items/{item}").json()["status"] == "available"
    assert page.locator(f"form[hx-post='/api/items/{item}/archive'] button").is_visible()
    page.locator(f"form[hx-post='/api/items/{item}/archive'] button").click()
    with page.expect_response(f"**/api/items/{item}/archive"):
        answer_in_app(page, True)
    page.wait_for_function("document.querySelector('h1 .status-chip').textContent.toLowerCase().includes('archived')")


def test_empty_fields_fold_behind_one_line_and_cards_collapse(page, ui_server, item):
    _open(page, ui_server, item)
    folds = page.locator("details.empty-fields")
    assert folds.count() == 2
    for fold in folds.all():
        assert fold.locator("table").is_hidden()
        rows = fold.locator("tr").count()
        assert fold.locator("summary").inner_text() == f"Empty fields ({rows})"
        fold.locator("summary").click()
        assert fold.locator("table").is_visible()
    card = page.locator("details.doc-section", has_text="Core Details").first
    card.locator("> summary").click()
    assert card.locator("table").first.is_hidden()


def test_tabs_are_details_pricing_files_history(page, ui_server, item):
    _open(page, ui_server, item)
    tabs = [x.split("\n")[0].strip() for x in page.locator("[role=tab]").all_inner_texts() if x.strip()]
    assert tabs == ["Details", "Pricing", "Files", "History"]
    page.locator("[role=tab]", has_text="History").click()
    assert page.get_by_text("System").count() + page.get_by_text("Created").count() > 0
