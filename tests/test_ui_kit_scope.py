# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The filter panel and status card styles belong to the components, not to the .list-page
wrapper: a page that renders ui.components.list_page.filter_panel or
ui.components.table.status_cards looks like the invoice list wherever it sits. Status cards have
one builder, table.status_cards, so every page family draws the same markup."""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml
from httpx import ASGITransport, AsyncClient

from test_helpers import make_test_token

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "ui" / "static" / "app.css").read_text()
_CSS_RULES = re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", CSS, flags=re.S))

# The component classes whose look must not depend on the page wrapping them.
_COMPONENT_CLASSES = ("status-cards", "status-card", "list-filters", "filter-field", "filter-actions")


def _selectors() -> list[str]:
    return [s.strip() for sels, _ in _CSS_RULES for s in sels.split(",")]


def _body(selector: str) -> str:
    bodies = [body for sels, body in _CSS_RULES if selector in (s.strip() for s in sels.split(","))]
    assert bodies, f"no rule for {selector}"
    return " ".join(bodies)


# ── CSS scope ────────────────────────────────────────────────────────────────

def test_component_styles_are_not_scoped_to_the_list_page():
    scoped = [s for s in _selectors() if s.startswith(".list-page ")
              and re.search(r"\.(%s)\b" % "|".join(_COMPONENT_CLASSES), s)]
    assert scoped == []


@pytest.mark.parametrize("selector, needle", [
    (".status-cards", "display: grid"),
    (".status-cards", "grid-template-columns: repeat(auto-fit, minmax(120px, 1fr))"),
    (".status-card", "min-width: 0"),
    (".status-card-label", "font-size: 10px"),
    (".status-card-label::before", "border-radius: 50%"),
    (".status-card--green .status-card-label::before", "var(--c-green)"),
    (".status-card-count", "font-size: 22px"),
    (".list-filters", "align-items: flex-end"),
    (".filter-field", "flex-direction: column"),
    (".filter-field-label", "font-size: 11px"),
    (".list-filters .form-input", "height: var(--control-h)"),
    (".filter-actions .btn", "height: var(--control-h)"),
])
def test_component_rules_apply_on_any_page(selector, needle):
    assert needle in _body(selector)


def test_list_page_keeps_only_its_page_layout():
    kept = sorted({s for s in _selectors() if s.startswith(".list-page ")})
    assert kept == [".list-page .doc-summary-alert", ".list-page .doc-summary-item + .doc-summary-item::before",
                    ".list-page .page-heading", ".list-page .page-subtitle", ".list-page .page-title"]


# ── One status card builder ──────────────────────────────────────────────────

def test_only_the_shared_builder_writes_status_card_markup():
    builder = ROOT / "ui" / "components" / "table.py"
    offenders = []
    for path in [*(ROOT / "ui").rglob("*.py"), *(ROOT / "default_modules").rglob("*.py")]:
        if path == builder or "tests" in path.parts:
            continue
        for n, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
            if re.search(r"""["'\s]status-card(s|-label|-count|-total)?["'\s]""", line):
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert offenders == []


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
    assert "display: grid" in _body(".status-cards")
