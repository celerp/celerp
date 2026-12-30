# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (INV-038): an inventory selection belongs to the view it was made on. A search,
a filter or another inventory view starts with nothing selected, so no bulk action can take a
row the reader cannot see. Paging keeps the selection and the bar says how many of its rows are
on other pages. A selected row on the page carries its current quantity."""
from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from ui.i18n import t
from .conftest import htmx_idle

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def items(api):
    tag = uuid.uuid4().hex[:6].upper()
    ids = []
    for i in range(2):
        r = api.post("/items", json={"sku": f"SEL{tag}-{i}", "name": f"Selection {tag} {i}", "status": "available",
                                     "quantity": 4, "sell_by": "piece"})
        assert r.status_code in {200, 201}, r.text
        ids.append(r.json().get("id") or r.json().get("entity_id"))
    return tag, ids


def _open(page, ui_server, query: str) -> None:
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/inventory?{query}", wait_until="load")
    htmx_idle(page)
    page.evaluate("CelerpSelection.clear()")


def _selected(page) -> int:
    return page.evaluate("CelerpSelection.count()")


def test_a_search_starts_with_nothing_selected(page, ui_server, items):
    tag, _ = items
    _open(page, ui_server, f"q=SEL{tag}-0")
    page.locator("input.row-select").first.check()
    expect(page.locator("#bulk-toolbar")).to_be_visible()
    page.locator(".list-filters #search-input").fill(f"SEL{tag}-1")
    page.wait_for_selector(f'#data-table td[data-col=sku]:has-text("SEL{tag}-1")')
    htmx_idle(page)
    assert _selected(page) == 0
    expect(page.locator("#bulk-toolbar")).to_be_hidden()
    assert page.locator("input.row-select:checked").count() == 0


@pytest.mark.parametrize("view", ["q=SEL{tag}-1", "q=SEL{tag}&status=available", "q=SEL{tag}&sell_by=piece"])
def test_another_view_starts_with_nothing_selected(page, ui_server, items, view):
    tag, _ = items
    _open(page, ui_server, f"q=SEL{tag}-0")
    page.locator("input.row-select").first.check()
    page.goto(f"{ui_server}/inventory?{view.format(tag=tag)}", wait_until="load")
    htmx_idle(page)
    assert page.locator("input.row-select").count() >= 1, "the view shows no rows to select"
    assert _selected(page) == 0
    expect(page.locator("#bulk-toolbar")).to_be_hidden()
    assert page.locator("input.row-select:checked").count() == 0


def test_paging_keeps_the_selection_and_says_how_many_rows_are_on_other_pages(page, ui_server, items):
    tag, _ = items
    _open(page, ui_server, f"q=SEL{tag}&per_page=1")
    page.locator("input.row-select").first.check()
    assert page.locator("#bulk-count").inner_text() == t("label.n_selected", n=1)
    page.goto(f"{ui_server}/inventory?q=SEL{tag}&per_page=1&page=2", wait_until="load")
    htmx_idle(page)
    assert _selected(page) == 1 and page.locator("input.row-select:checked").count() == 0
    expect(page.locator("#bulk-toolbar")).to_be_visible()
    assert page.locator("#bulk-count").inner_text() == t("label.n_selected_hidden", n=1, hidden=1)
    expect(page.locator("#bulk-clear-btn")).to_be_visible()
    # A sort is the same rows in another order: the selection stays.
    page.goto(f"{ui_server}/inventory?q=SEL{tag}&per_page=1&sort=sku&dir=asc", wait_until="load")
    htmx_idle(page)
    assert _selected(page) == 1


def test_a_selected_row_carries_its_current_quantity(page, ui_server, api, items):
    tag, ids = items
    _open(page, ui_server, f"q=SEL{tag}-1")
    page.locator("input.row-select").first.check()
    assert float(page.evaluate("Object.values(CelerpSelection.all())[0].qty")) == 4
    r = api.patch(f"/items/{ids[1]}", json={"fields_changed": {"quantity": {"old": 4, "new": 3}}})
    assert r.status_code == 200, r.text
    page.reload(wait_until="load")
    htmx_idle(page)
    assert page.locator("input.row-select:checked").count() == 1
    assert float(page.evaluate("Object.values(CelerpSelection.all())[0].qty")) == 3
    expect(page.locator(".list-footer-selected")).to_contain_text("3")
    expect(page.locator(".list-footer-selected")).not_to_contain_text("4")


def test_the_pager_and_a_sort_header_keep_the_selection(page, ui_server, items):
    """The links the page itself offers, which carry the column setup and the order with them."""
    tag, _ = items
    _open(page, ui_server, f"q=SEL{tag}&per_page=1")
    page.locator("input.row-select").first.check()
    page.locator("a.page-btn", has_text="2").first.click()
    page.wait_for_url("**page=2**")
    htmx_idle(page)
    assert _selected(page) == 1, page.url
    assert page.locator("#bulk-count").inner_text() == t("label.n_selected_hidden", n=1, hidden=1)
    page.locator("#data-table a.sort-link").first.click()
    htmx_idle(page)
    assert _selected(page) == 1, page.url


@pytest.fixture(scope="module")
def customers(api):
    tag = uuid.uuid4().hex[:6].upper()
    for i in range(2):
        r = api.post("/crm/contacts", json={"name": f"Selcust {tag} {i}", "contact_type": "customer"})
        assert r.status_code in {200, 201}, r.text
    return tag


def test_contacts_keep_a_selection_through_paging_and_drop_it_on_a_search(page, ui_server, customers):
    page.set_viewport_size({"width": 1470, "height": 900})
    page.goto(f"{ui_server}/contacts/customers?q=Selcust+{customers}&per_page=1", wait_until="load")
    htmx_idle(page)
    page.evaluate("CelerpSelection.clear()")
    page.locator("input.row-select").first.check()
    expect(page.locator("#contact-bulk-toolbar")).to_be_visible()
    page.locator("a.page-btn", has_text="2").first.click()
    page.wait_for_url("**page=2**")
    htmx_idle(page)
    assert _selected(page) == 1, page.url
    # A search with no match shows no row, so nothing may stay selected for Delete or Merge.
    page.locator("#search-input").fill(f"NOSUCH{customers}")
    page.wait_for_function("() => document.querySelectorAll('input.row-select').length === 0")
    htmx_idle(page)
    assert _selected(page) == 0, page.url
    expect(page.locator("#contact-bulk-toolbar")).to_be_hidden()
