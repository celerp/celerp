# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every list page is built from the same parts in the same order: cards, one row of filters with
Columns, the table, and a footer with the figures of every match over the pager."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser

ORDER = """() => {
  const top = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect().top : null; };
  return [top('.status-cards'), top('.list-toolbar'), top('#data-table, #doc-table, #list-table'), top('.list-footer')];
}"""
OVERFLOW = """() => [...document.querySelectorAll('.table-scroll-wrap')].map(b => b.scrollWidth - b.clientWidth)"""


@pytest.fixture(scope="module")
def stocked(api):
    tag = uuid.uuid4().hex[:5].upper()
    shelf = api.post("/companies/me/locations", json={"name": f"Gap shelf {tag}", "type": "warehouse"}).json()["id"]
    for i in range(3):
        r = api.post("/items", json={"sku": f"GL{tag}-{i}", "name": f"Gap list {tag} {i}", "quantity": i + 1, "sell_by": "piece",
                                     "category": f"Gap {tag}", "location_id": shelf, "retail_price": 10, "cost_price": 4})
        assert r.status_code in (200, 201), r.text
    return tag


@pytest.fixture(scope="module")
def customer(api):
    r = api.post("/crm/contacts", json={"name": f"Gap buyer {uuid.uuid4().hex[:5]}", "contact_type": "customer"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


@pytest.fixture(scope="module")
def invoices(api, customer):
    """One issued invoice of the buyer, one of nobody in particular."""
    for contact in (customer, None):
        r = api.post("/docs", json={"doc_type": "invoice", **({"contact_id": contact} if contact else {}), "line_items": [
            {"name": "Work", "description": "Work", "quantity": 1, "unit_price": 50, "line_total": 50}]})
        assert r.status_code in (200, 201), r.text
        assert api.post(f"/docs/{r.json()['id']}/finalize").status_code == 200


def _open(page, ui_server, path, width=1280):
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(f"{ui_server}{path}", wait_until="load")


@pytest.mark.parametrize("width", [1280, 1470])
def test_inventory_opens_with_the_planned_columns_all_in_view(page, ui_server, stocked, width):
    _open(page, ui_server, f"/inventory?q=GL{stocked}", width)
    heads = page.evaluate("""() => [...document.querySelectorAll('#data-table thead th[data-key]')]
      .filter(th => th.offsetParent).map(th => th.dataset.key)""")
    assert heads == ["sku", "name", "category", "status", "quantity", "location_name", "retail_price"]
    assert page.evaluate(OVERFLOW) == [0]


@pytest.mark.parametrize("path", ["/inventory", "/docs?type=invoice", "/lists?type=quotation", "/contacts/customers",
                                  "/contacts/vendors", "/docs?type=purchase_order", "/inventory?status=sold"])
def test_every_list_has_cards_then_one_filter_row_then_the_table_then_the_footer(page, ui_server, invoices, stocked, path):
    _open(page, ui_server, path)
    tops = page.evaluate(ORDER)
    shown = [t for t in tops if t is not None]
    assert tops[0] is not None and tops[1] is not None and shown == sorted(shown), tops
    # Every control of the filter row stands on one line.
    bottoms = page.evaluate("""() => [...document.querySelectorAll('.list-toolbar :is(input, select, summary, .btn)')]
      .filter(e => e.offsetParent && e.type !== 'hidden' && !e.closest('.doc-more-menu, .column-menu, .page-search-wrap button'))
      .map(e => Math.round(e.getBoundingClientRect().bottom))""")
    assert max(bottoms) - min(bottoms) <= 2, bottoms
    assert page.locator(".list-toolbar").get_by_text("Clear filters").count() == 1


def test_inventory_cards_show_a_label_a_count_and_a_value(page, ui_server, stocked):
    """Each card shows its count and the stock value at cost (GEN-095)."""
    _open(page, ui_server, "/inventory")
    assert page.locator(".status-card").count() == 5
    assert page.locator(".status-card-total").count() == 5


def test_typing_in_the_search_keeps_the_box_and_refreshes_the_rest(page, ui_server, stocked):
    _open(page, ui_server, "/inventory")
    box = page.locator("#search-input")
    box.click()
    page.evaluate("window.__box = document.getElementById('search-input')")
    page.keyboard.type(f"GL{stocked}-1", delay=20)
    page.wait_for_function("document.querySelectorAll('#data-table tbody tr.data-row').length === 1")
    assert page.evaluate("window.__box === document.activeElement && window.__box.isConnected")
    assert page.locator(".status-card-count").first.inner_text() == "1"
    assert "Items: 1" in page.locator(".list-footer-totals").inner_text()
    # The other filters keep the search when they are used next.
    with page.expect_navigation():
        page.locator("select[name=inventory_type]").select_option("stocked")
    assert f"q=GL{stocked}-1" in page.url


def test_more_filters_and_all_price_lists_open_and_close_by_keyboard(page, ui_server, stocked):
    _open(page, ui_server, f"/inventory?q=GL{stocked}")
    for button, shows in ((".filter-more > summary", "input[name=min_qty]"), (".list-figures summary", ".list-figures .doc-more-menu")):
        page.locator(button).focus()
        page.keyboard.press("Enter")
        target = page.locator(shows)
        target.wait_for(state="visible")
        inside = target.evaluate("e => { const b = e.getBoundingClientRect(); return b.top >= 0 && b.bottom <= innerHeight && b.right <= innerWidth }")
        assert inside
        page.keyboard.press("Escape")
        target.wait_for(state="hidden")
        assert page.evaluate(f"document.activeElement === document.querySelector({button!r})")


def test_invoices_filter_by_customer_and_currency_with_their_figures(page, ui_server, customer, invoices):
    _open(page, ui_server, "/docs?type=invoice")
    figures = [f.split(":")[0] for f in page.locator("#docs-summary .doc-summary-item").all_inner_texts()]
    assert figures[:5] == ["Invoices", "Total", "Paid", "Outstanding", "Overdue"]
    assert page.locator(".status-card").count() == 7
    picker = page.locator("#filter-contact_id, .filter-field:has(input[name=contact_id]) .combobox-input").first
    picker.click()
    picker.press_sequentially("Gap buyer", delay=20)
    page.locator(".combobox-option", has_text="Gap buyer").first.click()
    page.wait_for_url(lambda u: "contact_id=" in u)
    assert f"contact_id={customer.replace(':', '%3A')}" in page.url and "q=Gap" not in page.url
    assert page.locator("#doc-table tbody tr").count() == 1
    with page.expect_navigation():
        page.locator("select[name=currency]").select_option(index=1)
    assert "contact_id=" in page.url and "currency=" in page.url
    assert page.locator("#doc-table tbody tr").count() == 1


def test_an_empty_list_names_its_own_kind_and_offers_one_first_step(page, ui_server):
    texts = {}
    for kind in ("quotation", "transfer", "audit", "shipping_doc"):
        _open(page, ui_server, f"/lists?type={kind}&preset=all")
        card = page.locator(".empty-state-cta")
        if card.count():
            texts[kind] = card.locator(".empty-state-cta-msg").inner_text()
            assert card.locator(".empty-state-cta-btn").count() == 1 and card.locator(".empty-state-cta-hint").count() == 0
    assert len(set(texts.values())) == len(texts) >= 2, texts


def test_an_empty_period_reads_its_dates_as_the_page_writes_them(page, ui_server):
    _open(page, ui_server, "/lists?type=transfer&preset=custom&from=2020-01-02&to=2020-02-03")
    text = page.locator(".empty-state-cta-msg").inner_text()
    assert "2 Jan 2020" in text and "3 Feb 2020" in text and "2020-" not in text


def test_a_search_with_no_match_offers_the_way_back(page, ui_server, invoices):
    _open(page, ui_server, "/docs?type=invoice&q=no-such-number")
    card = page.locator(".empty-state-cta")
    assert "No results" in card.inner_text()
    with page.expect_navigation():
        card.locator("a").click()
    assert "q=" not in page.url and page.locator("#doc-table tbody tr").count() >= 2


def test_customer_cards_open_the_documents_they_count(page, ui_server, customer, invoices):
    _open(page, ui_server, "/contacts/customers")
    card = page.locator(".status-card", has_text="Unpaid invoices")
    count = int(card.locator(".status-card-count").inner_text())
    with page.expect_navigation():
        card.click()
    assert page.locator(".status-card--active .status-card-count").inner_text() == str(count)


def test_work_orders_has_one_first_step_and_a_hint_that_stays_closed(page, ui_server):
    _open(page, ui_server, "/manufacturing/production")
    assert page.locator(".page-header .btn--primary, .page-actions .btn--primary").count() == 1
    hint = page.locator(".info-banner")
    hint.get_by_role("button").click()
    assert hint.count() == 0
    page.reload(wait_until="load")
    assert hint.count() == 0
