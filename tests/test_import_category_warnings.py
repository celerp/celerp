# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""INV-014: the item import review warns, and never blocks, when a row's category has no fields of
its own, or when it differs only by case from another category (Cheese and cheese) in the file or
in the company; one click makes those rows use the category to keep. Case is ignored for the
duplicate check only."""
from __future__ import annotations

import csv
import io
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from test_helpers import register_admin

_CHEESE_FIELDS = [{"key": "aged_months", "label": "Aged months", "type": "number"}]


def _row(sku: str, category: str) -> dict:
    return {"sku": sku, "name": f"Item {sku}", "quantity": "1", "sell_by": "piece", "category": category}


async def _preview(client, h, rows) -> dict:
    r = await client.post("/items/import/rows/preview", json={"rows": rows, "upsert": False, "idempotency_key": "cw"},
                          headers=h)
    assert r.status_code == 200, r.text
    return r.json()


@pytest_asyncio.fixture
async def owner(client):
    tok = await register_admin(client)
    h = {"Authorization": f"Bearer {tok}"}
    r = await client.patch("/companies/me/category-schema/Cheese", json={"fields": _CHEESE_FIELDS}, headers=h)
    assert r.status_code == 200, r.text
    return tok, h


def _codes(plan: dict) -> list[tuple]:
    return sorted((w["code"], w["category"], w.get("use"), tuple(w["rows"])) for w in plan["category_warnings"])


@pytest.mark.asyncio
async def test_a_category_with_fields_matched_in_any_case_gives_no_warning(client, owner):
    _tok, h = owner
    plan = await _preview(client, h, [_row("A1", "Cheese"), _row("A2", "cheese"), _row("A3", "CHEESE")])
    assert plan["category_warnings"] == []
    assert plan["errors"] == [] and plan["preview_hash"]


@pytest.mark.asyncio
async def test_new_categories_differing_only_by_case_warn_and_name_the_one_to_use(client, owner):
    _tok, h = owner
    plan = await _preview(client, h, [_row("B1", "Snacks"), _row("B2", "snacks"), _row("B3", "Snacks")])
    assert _codes(plan) == [
        ("category_case", "snacks", "Snacks", (2,)),
        ("category_no_schema", "Snacks", None, (1, 3)),
    ]
    assert plan["errors"] == [] and plan["preview_hash"], "a warning never blocks the import"


@pytest.mark.asyncio
async def test_a_category_only_items_carry_that_differs_by_case_from_one_with_fields(client, owner):
    _tok, h = owner
    r = await client.post("/items", json={"sku": "OLD-1", "name": "Old", "quantity": 1, "sell_by": "piece",
                                          "category": "cheese"}, headers=h)
    assert r.status_code == 200, r.text
    plan = await _preview(client, h, [_row("C1", "cheese")])
    assert _codes(plan) == [("category_case", "cheese", "Cheese", (1,))]
    assert plan["errors"] == []


@pytest.mark.asyncio
async def test_a_category_with_no_fields_warns_once_with_its_rows(client, owner):
    _tok, h = owner
    plan = await _preview(client, h, [_row("D1", "Gadgets"), _row("D2", "Cheese"), _row("D3", "Gadgets")])
    assert _codes(plan) == [("category_no_schema", "Gadgets", None, (1, 3))]
    assert plan["errors"] == []


@pytest.mark.asyncio
async def test_excluded_rows_and_blank_categories_are_not_warned_about(client, owner):
    _tok, h = owner
    r = await client.post("/items/import/rows/preview", headers=h, json={
        "rows": [_row("E1", "Gadgets"), _row("E2", "")], "upsert": False, "idempotency_key": "cw2",
        "decisions": {"exclude": [1]}})
    assert r.status_code == 200, r.text
    assert r.json()["category_warnings"] == []


# ── The review page ──────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def review(client, owner):
    """(UI client over the real API, token) for the owner."""
    from celerp.main import app as api_app
    from ui.app import app as ui_app

    tok, _h = owner

    def _bridged(token=None, **_kw):  # the interactive and the bulk transport alike
        return AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"} if token else {}, follow_redirects=True)

    with patch("ui.api_client._local_client", _bridged):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                               follow_redirects=False, cookies={"celerp_token": tok}) as c:
            yield c, tok


async def _stage(tok: str, rows: list[dict]) -> str:
    from ui.routes.csv_import import stash_import_csv

    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return await stash_import_csv(tok, out.getvalue(), {"upsert": False, "decisions": {}, "source": {}})


@pytest.mark.asyncio
async def test_the_review_shows_both_warnings_and_one_click_uses_the_category(review):
    from ui.i18n import t
    from ui.routes.csv_import import load_import_draft

    c, tok = review
    ref = await _stage(tok, [_row("F1", "Snacks"), _row("F2", "snacks"), _row("F3", "Gadgets")])
    page = (await c.get(f"/inventory/import/draft/{ref}")).text
    assert 'class="import-category-warnings' in page
    assert t("inventory.import_category_case", category="snacks", use="Snacks", rows="2") in page
    assert t("inventory.import_category_no_schema", category="Gadgets", rows="3") in page
    assert 'hx-post="/inventory/import/use-category"' in page
    assert t("inventory.import_use_category", category="Snacks") in page
    assert 'name="preview_hash"' in page  # nothing blocks: the import button is offered

    _csv, _draft, rev = await load_import_draft(tok, ref)
    fixed = await c.post("/inventory/import/use-category",
                         data={"csv_ref": ref, "revision": str(rev), "category": "snacks", "use": "Snacks"})
    assert fixed.status_code == 200, fixed.text
    csv_text, _draft, _rev = await load_import_draft(tok, ref)
    assert [r["category"] for r in csv.DictReader(io.StringIO(csv_text))] == ["Snacks", "Snacks", "Gadgets"]
    assert t("inventory.import_category_case", category="snacks", use="Snacks", rows="2") not in fixed.text


@pytest.mark.asyncio
async def test_a_file_with_known_categories_shows_no_warning(review):
    c, tok = review
    ref = await _stage(tok, [_row("G1", "cheese"), _row("G2", "Cheese")])
    page = (await c.get(f"/inventory/import/draft/{ref}")).text
    assert "import-category-warnings" not in page
