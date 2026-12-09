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
    assert box.select_one(".table-scroll-wrap") is not None, "no table in the box"
    footer = box.select_one(".list-footer")
    assert footer is not None, "no footer in the box"
    assert footer.select_one(".list-footer-selected") is not None
    return box, footer


async def _contact(client, tok) -> str:
    r = await client.post("/crm/contacts", json={"name": "Footer Co", "contact_type": "customer"}, headers=_h(tok))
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
