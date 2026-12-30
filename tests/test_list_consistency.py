# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Every list page follows one standard (GEN-093 to GEN-096): a breadcrumb above the title, a
footer that pages with Rows per page on the left, the range in the middle and the page buttons on
the right, status cards with a count and a value, and a Columns button at the right end of the
filter bar."""
from __future__ import annotations

import re

import httpx
import pytest
from bs4 import BeautifulSoup

from test_helpers import register_admin
from ui.i18n import t


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def ui(monkeypatch):
    """The UI as the browser reaches it, rendering from the real API: ui(token) is a client."""
    import celerp.main
    import ui.api_client as api
    from ui.app import app as ui_app

    def make(token=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {token}"} if token else {})}
        return httpx.AsyncClient(base_url="http://api", headers=merged, timeout=timeout,
                                 transport=httpx.ASGITransport(app=celerp.main.app), follow_redirects=follow_redirects)

    monkeypatch.setattr(api, "_local_client", make)
    return lambda tok: httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://ui",
                                         cookies={"celerp_token": tok})


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


async def _invoice(client, tok, amount: float = 100.0, *, finalize: bool = True) -> str:
    r = await client.post("/crm/contacts", json={"name": "List Co", "contact_type": "customer"}, headers=_h(tok))
    assert r.status_code in (200, 201), r.text
    r = await client.post("/docs", json={"doc_type": "invoice", "contact_id": r.json()["id"], "line_items": [
        {"name": "Service", "quantity": 1, "unit_price": amount, "line_total": amount}], "total": amount}, headers=_h(tok))
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    if finalize:
        assert (await client.post(f"/docs/{eid}/finalize", json={}, headers=_h(tok))).status_code == 200
    return eid


async def _quotation(client, tok, **body) -> str:
    r = await client.post("/lists", json={"list_type": "quotation", "contact_name": "Ann", "line_items": [
        {"name": "Ring", "quantity": 1, "unit_price": 10.0, "line_total": 10.0}], "total": 10.0, **body},
        headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()["id"]


# The list pages of the standard, and the dashboard and Reconcile, which had no breadcrumb.
_CRUMB_PAGES = ["/dashboard", "/inventory", "/docs?type=invoice", "/lists?type=quotation",
                "/docs?type=purchase_order", "/docs?type=bill", "/contacts/customers", "/contacts/vendors",
                "/payments", "/accounting/reconcile/start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _CRUMB_PAGES)
async def test_every_list_page_has_one_breadcrumb_above_its_title(client, ui, path):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get(path)
        assert r.status_code == 200, r.text
    soup = _soup(r.text)
    crumbs = soup.select(".breadcrumbs")
    assert len(crumbs) == 1, f"{len(crumbs)} breadcrumbs on {path}"
    title = soup.select_one(".page-title").get_text(strip=True)
    # The breadcrumb comes before the title in the page.
    assert crumbs[0].find_next(class_="page-title") is not None
    assert crumbs[0].select_one(".breadcrumb-current").get_text(strip=True) == title
    if path != "/dashboard":
        first = crumbs[0].select_one("a.breadcrumb-link")
        assert first is not None and first["href"] == "/dashboard"
        assert first.get_text(strip=True) == t("nav.dashboard")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/finance/company-details", "/settings/sales"])
async def test_pages_that_had_a_breadcrumb_keep_one(client, ui, path):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get(path)
        assert r.status_code == 200
    assert len(_soup(r.text).select(".breadcrumbs")) == 1


def _pager(html: str):
    pager = _soup(html).select_one("[data-list-fill] .list-footer .pagination")
    assert pager is not None, "no pager in the pinned footer"
    return pager


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/docs?type=invoice", "/payments?preset=all"])
async def test_the_footer_pages_with_rows_per_page_left_range_middle_buttons_right(client, ui, path):
    tok = await register_admin(client)
    eid = await _invoice(client, tok)
    r = await client.post(f"/docs/{eid}/payment", json={"amount": 100.0, "method": "cash", "bank_account": "1111",
                                                        "payment_date": "2026-01-15"}, headers=_h(tok))
    assert r.status_code in (200, 201), r.text
    async with ui(tok) as c:
        r = await c.get(path)
        assert r.status_code == 200
    parts = [child for child in _pager(r.text).children if getattr(child, "name", None)]
    assert [p.name for p in parts] == ["select", "span", "div"], parts
    assert "per-page-select" in parts[0]["class"] and "page-count" in parts[1]["class"]
    assert "page-buttons" in parts[2]["class"] and parts[2].select(".page-btn")
    options = parts[0].select("option")
    assert [o.get_text(strip=True) for o in options] == [t("table.per_page_option", n=n) for n in (20, 50, 100)]
    assert options[1].has_attr("selected")


@pytest.mark.asyncio
async def test_payments_page_by_the_rows_per_page(client, ui):
    tok = await register_admin(client)
    for amount in (10.0, 20.0, 30.0):
        eid = await _invoice(client, tok, amount)
        r = await client.post(f"/docs/{eid}/payment", json={"amount": amount, "method": "cash", "bank_account": "1111",
                                                            "payment_date": "2026-01-15"}, headers=_h(tok))
        assert r.status_code in (200, 201), r.text
    async with ui(tok) as c:
        r = await c.get("/payments?preset=all&per_page=2")
        assert r.status_code == 200
        rows = _soup(r.text).select("#payments-table tbody tr.data-row")
        assert len(rows) == 2
        assert t("table.page_range", first="1", last="2", total="3") in _pager(r.text).get_text(" ", strip=True)
        r = await c.get("/payments?preset=all&per_page=2&page=2")
        assert len(_soup(r.text).select("#payments-table tbody tr.data-row")) == 1


def _cards(html: str) -> list[tuple[str, str, str | None]]:
    out = []
    for card in _soup(html).select("a.status-card"):
        total = card.select_one(".status-card-total")
        out.append((card.select_one(".status-card-label").get_text(strip=True),
                    card.select_one(".status-card-count").get_text(strip=True),
                    total.get_text(strip=True) if total else None))
    return out


@pytest.mark.asyncio
async def test_inventory_cards_show_a_count_and_the_stock_value_at_cost(client, ui):
    tok = await register_admin(client)
    for sku, qty, cost in (("CARD-1", 2, 30.0), ("CARD-2", 1, 12.5)):
        r = await client.post("/items", json={"sku": sku, "name": sku, "quantity": qty, "cost_total": cost,
                                              "sell_by": "piece"}, headers=_h(tok))
        assert r.status_code in (200, 201), r.text
    valuation = (await client.get("/items/valuation", headers=_h(tok))).json()
    assert valuation["cost_by_status"].get("available") == valuation["cost_total"]
    async with ui(tok) as c:
        r = await c.get("/inventory")
        assert r.status_code == 200
    cards = {card[0]: card for card in _cards(r.text)}
    every, available = cards[t("doc.all")], cards[t("chip.available")]
    assert every[1] == str(valuation["total_scoped_count"])
    assert available[1] == str(valuation["count_by_status"]["available"])
    # The All card and Available value the stock at cost; the new items are drafts, not stock yet.
    assert every[2] == available[2] and valuation["cost_total"] in available[2].replace(",", "")
    assert cards[t("status.drafts")][1] == "2" and cards[t("status.drafts")][2].endswith("0.00")
    # Every card carries a value line, so the counts stay level.
    assert all(card[2] is not None for card in cards.values())


@pytest.mark.asyncio
async def test_quotation_cards_follow_the_standard_set(client, ui):
    tok = await register_admin(client)
    await _quotation(client, tok)  # a draft
    issued = await _quotation(client, tok)
    sent = await _quotation(client, tok)
    void = await _quotation(client, tok)
    for eid in (issued, sent, void):
        assert (await client.post(f"/lists/{eid}/finalize", headers=_h(tok))).status_code == 200
    assert (await client.post(f"/lists/{sent}/send", json={"idempotency_key": "q-send"}, headers=_h(tok))).status_code == 200
    assert (await client.post(f"/lists/{void}/void", json={"idempotency_key": "q-void"}, headers=_h(tok))).status_code == 200
    async with ui(tok) as c:
        r = await c.get("/lists?type=quotation&preset=all")
        assert r.status_code == 200
        cards = _cards(r.text)
        assert [card[0] for card in cards] == [t("doc.all"), t("status.draft"), t("enum.doc_status.issued"),
                                               t("enum.doc_status.sent"), t("enum.doc_status.accepted"),
                                               t("enum.doc_status.expired"), t("enum.doc_status.void")]
        counts = {card[0]: card[1] for card in cards}
        assert counts[t("doc.all")] == "2"
        assert counts[t("status.draft")] == "1"
        assert counts[t("enum.doc_status.issued")] == "1"
        assert counts[t("enum.doc_status.sent")] == "1"
        assert counts[t("enum.doc_status.accepted")] == "0"
        assert counts[t("enum.doc_status.expired")] == "0"
        assert counts[t("enum.doc_status.void")] == "1"
        assert all(card[2] is not None for card in cards)
        # A card opens the quotations it counts.
        soup = _soup(r.text)
        link = next(a for a in soup.select("a.status-card")
                    if a.select_one(".status-card-label").get_text(strip=True) == t("enum.doc_status.sent"))
        r = await c.get(link["href"])
        rows = _soup(r.text).select("#list-table tbody tr.data-row")
        assert len(rows) == 1
        link = next(a for a in soup.select("a.status-card")
                    if a.select_one(".status-card-label").get_text(strip=True) == t("enum.doc_status.issued"))
        r = await c.get(link["href"])
        assert len(_soup(r.text).select("#list-table tbody tr.data-row")) == 1


@pytest.mark.asyncio
async def test_a_quotations_page_has_no_type_dropdown(client, ui):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get("/lists?type=quotation")
        soup = _soup(r.text)
        assert soup.select_one("#list-filters select[name=type]") is None
        assert soup.select_one('#list-filters input[type=hidden][name=type]')["value"] == "quotation"
        # The page of every list type keeps the dropdown.
        r = await c.get("/lists")
        assert _soup(r.text).select_one("#list-filters select[name=type]") is not None


@pytest.mark.asyncio
async def test_documents_of_type_quotation_open_the_quotations_list(client, ui):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get("/docs?type=quotation&q=abc", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == "/lists?type=quotation&q=abc"


@pytest.mark.asyncio
@pytest.mark.parametrize("path, table", [("/docs?type=invoice", "docs"), ("/lists?type=quotation", "lists"),
                                         ("/docs?type=purchase_order&view=drafts", "docs"), ("/payments?preset=all", "payments")])
async def test_columns_sits_at_the_right_end_of_the_filter_bar(client, ui, path, table):
    tok = await register_admin(client)
    await _invoice(client, tok)
    issued = await _quotation(client, tok)
    assert (await client.post(f"/lists/{issued}/finalize", headers=_h(tok))).status_code == 200
    # A draft purchase order: the drafts view lists it whatever its date.
    r = await client.post("/docs", json={"doc_type": "purchase_order", "contact_name": "Vend", "line_items": [
        {"name": "Part", "quantity": 1, "unit_price": 5.0, "line_total": 5.0}], "total": 5.0}, headers=_h(tok))
    assert r.status_code == 200, r.text
    async with ui(tok) as c:
        r = await c.get(path)
        assert r.status_code == 200
    soup = _soup(r.text)
    toolbar = soup.select_one(".list-toolbar")
    last = [child for child in toolbar.children if getattr(child, "name", None)][-1]
    assert "column-manager-row" in last["class"]
    assert last.select_one("#col-mgr-btn").get_text(strip=True) == t("btn.columns")
    # The menu names the columns the table shows, each tied to its header by key.
    keys = [i["value"] for i in last.select("#col-mgr-menu input[type=checkbox]")]
    headers = [th["data-key"] for th in soup.select("table.data-table thead th[data-key]")]
    assert keys and set(keys) <= set(headers), (keys, headers)
    # Its setup saves under the page's own table name, one per page whatever the type shown, so
    # a user's setups stay well inside the cap.
    assert f'"table": "{table}"' in r.text.replace("&quot;", '"'), table
    r = await client.patch("/companies/me/column-prefs", json={"prefs": {table: {"order": keys[::-1]}}}, headers=_h(tok))
    assert r.status_code == 200, r.text


# GEN-097: an empty value reads as a muted "Not set"; a zero stays a zero.
def test_an_empty_table_value_is_the_empty_mark_and_a_zero_is_a_value():
    from fasthtml.common import to_xml
    from ui.components.table import EMPTY, format_cell
    assert 'class="cell-empty cell-unset"' in to_xml(format_cell(None))
    assert 'class="cell-empty cell-unset"' in to_xml(format_cell("", "date"))
    assert format_cell(0, "money", "USD") == "$0.00"
    assert format_cell("Ann") == "Ann"
    assert EMPTY not in format_cell(0, "money", "USD")


def test_the_empty_mark_reads_not_set_in_a_muted_colour():
    from pathlib import Path
    css = Path(__file__).resolve().parents[1].joinpath("ui/static/app.css").read_text()
    assert re.search(r"\.cell-unset::after \{ content: var\(--not-set, \"--\"\); [^}]*color: var\(--c-text2\)", css)
    # A "does not apply" mark keeps its dashes: only a value the user can set reads "Not set".
    assert not re.search(r"^\.cell-empty::after", css, re.M)


def _empty_cells(soup, selector: str) -> list:
    return [td for td in soup.select(selector) if td.select_one(".cell-unset")]


@pytest.mark.asyncio
async def test_empty_values_read_not_set_on_customers_a_customer_company_details_and_invoices(client, ui):
    tok = await register_admin(client)
    r = await client.post("/crm/contacts", json={"name": "Blank Fields Ltd", "contact_type": "customer"}, headers=_h(tok))
    assert r.status_code in (200, 201), r.text
    blank = r.json()["id"]
    await _invoice(client, tok)  # no due date
    async with ui(tok) as c:
        pages = {path: (await c.get(path)) for path in
                 ("/contacts/customers", f"/contacts/{blank}", "/finance/company-details", "/docs?type=invoice")}
    for path, r in pages.items():
        assert r.status_code == 200, (path, r.text[:300])
        soup = _soup(r.text)
        main = soup.select_one("#main-content")
        assert f'--not-set:"{t("doc.not_set")}"' in main.get("style", ""), path
    customers = _soup(pages["/contacts/customers"].text)
    row = next(tr for tr in customers.select("tr.data-row") if "Blank Fields Ltd" in tr.get_text())
    assert _empty_cells(row, "td"), row
    assert _empty_cells(_soup(pages[f"/contacts/{blank}"].text), "td.cell--clickable")
    assert _empty_cells(_soup(pages["/finance/company-details"].text), "td.cell--clickable")
    invoices = _soup(pages["/docs?type=invoice"].text)
    assert _empty_cells(invoices, "#doc-table td[data-col=due]")
    assert not _empty_cells(invoices, "#doc-table td[data-col=total]")
