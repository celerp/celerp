# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Every page family draws status cards through table.status_cards, with the same markup,
including pages outside the .list-page wrapper."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token

def _structure(ft) -> list[tuple]:
    """Each card as (tag, base class, child classes); colour and active modifiers left out."""
    soup = BeautifulSoup(to_xml(ft), "html.parser")
    grid = soup.select_one(".status-cards")
    assert grid is not None
    return [(card.name, card["class"][0], tuple(c["class"][0] for c in card.find_all(recursive=False)))
            for card in grid.find_all(recursive=False)]


def test_every_page_family_renders_the_same_card_structure():
    from ui.components.table import status_cards
    from ui.routes.documents import _doc_status_cards
    from ui.routes.inventory import _inventory_status_cards
    from ui.routes.manufacturing import _mfg_status_cards

    shared = _structure(status_cards([{"label": "Paid", "count": 1, "status": "paid", "color": "green"}], "/x"))
    invoices = _structure(_doc_status_cards({"count_by_status": {"paid": 2}}, "invoice"))
    inventory = _structure(_inventory_status_cards({"available": 3}, ""))
    manufacturing = _structure(_mfg_status_cards([{"status": "planned"}], "", "/manufacturing"))
    label_count = ("status-card-label", "status-card-count")
    for family in (shared, invoices, inventory, manufacturing):
        assert family
        for tag, base, children in family:
            assert (tag, base) == ("a", "status-card")
            assert children[:2] == label_count and set(children[2:]) <= {"status-card-total"}


# ── A page outside .list-page ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reconciliation_history_renders_the_card_grid_outside_the_list_page():
    from ui.app import app as ui_app
    bank = {"id": "b1", "bank_name": "Demo Bank", "currency": "USD", "chart_account_code": "1112"}
    with patch("ui.api_client.get_bank_account", new=AsyncMock(return_value=bank)), \
         patch("ui.api_client.get_bank_reconciliations", new=AsyncMock(return_value={"items": []})):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await client.get("/accounting/reconcile/history/b1")
    assert r.status_code == 200, r.text[:500]
    soup = BeautifulSoup(r.text, "html.parser")
    grid = soup.select_one(".status-cards")
    assert grid is not None and grid.select(".status-card")
    assert grid.find_parent(class_="list-page") is None
