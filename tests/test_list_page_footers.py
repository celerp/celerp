# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-069 on the list pages that did not have it yet: the table and a pinned footer sit in one
box that fills a tall window ([data-list-fill]); the footer's first row counts every match (or
says N selected while rows are ticked), and pages that already paged keep their rows per page,
range and pager under it. A live search sends the count again with the rows it found."""
from __future__ import annotations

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


def _fill_box(html: str):
    """The page's [data-list-fill] box: it holds the table's scroll box and the footer."""
    soup = BeautifulSoup(html, "html.parser")
    boxes = soup.select("[data-list-fill]")
    assert len(boxes) == 1, f"{len(boxes)} [data-list-fill] boxes"
    box = boxes[0]
    wrap = box.select_one(".table-scroll-wrap")
    assert wrap is not None, "no table in the box"
    # A table's column header stays at the top of its scrolling rows.
    assert all("sticky-head" in tbl.get("class", []) for tbl in wrap.select("table.data-table")[:1])
    footer = box.select_one(".list-footer")
    assert footer is not None, "no footer in the box"
    assert footer.select_one(".list-footer-selected") is not None
    return box, footer


async def _contact(client, tok, contact_type: str = "customer") -> str:
    r = await client.post("/crm/contacts", json={"name": f"Footer {contact_type}", "contact_type": contact_type},
                          headers=_h(tok))
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_subscriptions_list_fills_the_window_with_a_footer_count(client, ui):
    tok = await register_admin(client)
    cid = await _contact(client, tok)
    for _ in range(2):
        r = await client.post("/docs", json={"doc_type": "subscription_invoice", "contact_id": cid, "line_items": [
            {"name": "Hosting", "description": "Hosting", "quantity": 1, "unit_price": 5.0, "line_total": 5.0}]},
            headers=_h(tok))
        assert r.status_code == 200, r.text
    async with ui(tok) as c:
        r = await c.get("/subscriptions?direction=sales&status=draft")
        assert r.status_code == 200
        _box, footer = _fill_box(r.text)
        count = t("label.list_count", label=t("nav.subscriptions_sales"), count=2)
        assert footer.select_one("#sub-count").get_text(" ", strip=True) == count
        # The pager stays: rows per page, the range and the page links.
        assert footer.select_one("select") is not None and "1-2 of 2" in footer.get_text(" ", strip=True)
        # A live search sends the count of what it found with its rows.
        r = await c.get("/subscriptions/search?direction=sales&status=draft&q=nothing-matches")
        soup = BeautifulSoup(r.text, "html.parser")
        oob = soup.select_one("#sub-count")
        assert oob is not None and oob.get("hx-swap-oob") == "true"
        assert oob.get_text(" ", strip=True) == t("label.list_count", label=t("nav.subscriptions_sales"), count=0)


async def _item(client, tok, sku: str) -> str:
    r = await client.post("/items", json={"name": sku, "sku": sku, "quantity": 5, "sell_by": "piece"}, headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _run(client, tok, n: int) -> str:
    ring, gold = await _item(client, tok, f"FOOT-{n}"), await _item(client, tok, f"GOLD-{n}")
    r = await client.post("/manufacturing", json={"description": "Make rings", "output_item_id": ring, "quantity": 1,
                                                  "inputs": [{"item_id": gold, "quantity": 1}]}, headers=_h(tok))
    assert r.status_code == 200, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_work_orders_fill_the_window_with_a_footer_count(client, ui):
    tok = await register_admin(client)
    await _run(client, tok, 1)
    await _run(client, tok, 2)
    async with ui(tok) as c:
        r = await c.get("/manufacturing/production")
        assert r.status_code == 200
        box, footer = _fill_box(r.text)
        assert box.select_one("#mfg-table") is not None
        assert footer.select_one("#mfg-count").get_text(" ", strip=True) == t(
            "label.list_count", label=t("manufacturing.work_in_progress"), count=2)
        # The search swaps the rows and sends their count with them.
        r = await c.get("/manufacturing/search?q=no-such-run")
        oob = BeautifulSoup(r.text, "html.parser").select_one("#mfg-count")
        assert oob is not None and oob.get("hx-swap-oob") == "true"
        assert oob.get_text(" ", strip=True) == t("label.list_count", label=t("manufacturing.work_in_progress"), count=0)


@pytest.mark.asyncio
async def test_planning_board_fills_the_window_with_a_footer_count(client, ui):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get("/manufacturing")
        assert r.status_code == 200
        _box, footer = _fill_box(r.text)
        assert footer.select_one("#mfg-count").get_text(" ", strip=True) == t(
            "label.list_count", label=t("manufacturing.demand_planning"), count=0)
        r = await c.get("/manufacturing/to-make-search?q=x")
        oob = BeautifulSoup(r.text, "html.parser").select_one("#mfg-count")
        assert oob is not None and oob.get("hx-swap-oob") == "true"


@pytest.mark.asyncio
async def test_lists_fill_the_window_with_their_footer(client, ui):
    tok = await register_admin(client)
    r = await client.post("/lists", json={"list_type": "quotation", "contact_name": "Ann",
                                          "line_items": [{"name": "Ring", "quantity": 1, "unit_price": 9.0, "line_total": 9.0}]},
                          headers=_h(tok))
    assert r.status_code == 200, r.text
    async with ui(tok) as c:
        r = await c.get("/lists?type=quotation&status=draft")
        assert r.status_code == 200
        box, footer = _fill_box(r.text)
        assert box.get("id") == "list-content" and box.select_one("#list-table") is not None
        assert footer.select_one("#lists-summary") is not None


async def _paid(client, tok, doc_type: str, amount: float) -> str:
    cid = await _contact(client, tok, "vendor" if doc_type == "bill" else "customer")
    r = await client.post("/docs", json={"doc_type": doc_type, "contact_id": cid, "line_items": [
        {"name": "Service", "quantity": 1, "unit_price": amount, "line_total": amount}], "total": amount}, headers=_h(tok))
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert (await client.post(f"/docs/{eid}/finalize", json={}, headers=_h(tok))).status_code == 200
    r = await client.post(f"/docs/{eid}/payment", json={"amount": amount, "method": "cash", "bank_account": "1111",
                                                        "payment_date": "2026-01-15"}, headers=_h(tok))
    assert r.status_code in (200, 201), r.text
    return eid


def _cards(html: str) -> dict[str, tuple[str, str | None, bool]]:
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    for card in soup.select("a.status-card"):
        total = card.select_one(".status-card-total")
        out[card.select_one(".status-card-label").get_text(strip=True)] = (
            card.select_one(".status-card-count").get_text(strip=True), total.get_text(strip=True) if total else None,
            "status-card--active" in " ".join(card.get("class", [])))
    return out


@pytest.mark.asyncio
async def test_payments_direction_is_a_status_card_and_the_totals_sit_in_the_footer(client, ui):
    tok = await register_admin(client)
    await _paid(client, tok, "invoice", 120.0)
    await _paid(client, tok, "bill", 45.0)
    async with ui(tok) as c:
        r = await c.get("/payments?preset=all")
        assert r.status_code == 200
        soup = BeautifulSoup(r.text, "html.parser")
        # No tab row: the direction is a card, and the cards are a single-select filter in the URL.
        assert soup.select_one(".category-tabs") is None
        cards = _cards(r.text)
        assert cards[t("doc.all")][:1] == ("2",) and cards[t("doc.all")][2]
        assert cards[t("doc.received")][0] == "1" and "120.00" in cards[t("doc.received")][1]
        assert cards[t("doc.sent")][0] == "1" and "45.00" in cards[t("doc.sent")][1]
        assert cards[t("doc.voided")][0] == "0"
        received = soup.select_one(f'a.status-card[href*="tab=received"]')
        assert received is not None and "preset=all" in received["href"]
        _box, footer = _fill_box(r.text)
        assert t("label.list_count", label=t("documents.payments"), count=2) in footer.get_text(" ", strip=True)

        r = await c.get("/payments?preset=all&tab=sent")
        assert _cards(r.text)[t("doc.sent")][2]
        rows = BeautifulSoup(r.text, "html.parser").select("#payments-table tbody tr.data-row")
        assert len(rows) == 1
        _box, footer = _fill_box(r.text)
        assert t("label.list_count", label=t("documents.payments"), count=1) in footer.get_text(" ", strip=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/accounting?preset=all", "/reports/extended-journal?preset=all"])
async def test_journal_totals_and_pager_sit_in_the_pinned_footer(client, ui, path):
    tok = await register_admin(client)
    await _paid(client, tok, "invoice", 80.0)
    async with ui(tok) as c:
        r = await c.get(path)
        assert r.status_code == 200
        box, footer = _fill_box(r.text)
        assert box.select_one("#journal-table") is not None
        # The debit and credit totals are the footer's first row, and nowhere else on the page.
        assert footer.select_one(".list-footer-totals #journal-totals") is not None
        assert len(BeautifulSoup(r.text, "html.parser").select("#journal-totals")) == 1


@pytest.mark.asyncio
async def test_received_documents_fill_the_window_with_a_footer_count(client, ui):
    tok = await register_admin(client)
    async with ui(tok) as c:
        r = await c.get("/docs/received")
        assert r.status_code == 200
        box, footer = _fill_box(r.text)
        assert box.select_one("#received-table") is not None
        assert footer.get_text(" ", strip=True) == t("label.list_count", label=t("received.title"), count=0)


def test_every_list_footer_is_built_by_list_footer():
    """GEN-077: no page builds the footer by hand (totals, the selection line and the pager in a
    Div of class list-footer); every one is list_footer() of the list kit, so they never drift."""
    import pathlib
    import re as _re
    root = pathlib.Path(__file__).resolve().parents[1]
    kit = root / "ui" / "components" / "list_page.py"
    sources = [*root.glob("ui/**/*.py"), *root.glob("default_modules/*/celerp_*/**/*.py")]
    hand_built = [f"{p.relative_to(root)}:{n}" for p in sources if p != kit
                  for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                  if _re.search(r"""cls=["']list-footer["']""", line)]
    assert not hand_built, hand_built
