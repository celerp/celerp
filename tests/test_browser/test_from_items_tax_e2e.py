# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""End to end: a line added to a document in a new company with demo items is taxed once.

Real API and UI servers on Postgres: the company takes its tax regime from its default
location's country, the demo items are seeded the way setup seeds them, and lines are added
through every path a user has: "Send to" from inventory, "Add to document", a scan and the
document editor's item picker.

- A line takes every default tax of the company, never only the first: a company set up before
  IGST became the India default holds CGST 9% and SGST 9% both as defaults, 18% in all.
- A draft taxed as a whole (document taxes) keeps its taxation: a new line takes the taxes its
  lines all carry, copied whole, never a company default, so a tax renamed or changed in
  settings since is never charged next to the one the document holds. Where the lines differ
  the new line takes none, and the editor shows "--" for the user to set.
- A tax picked for a line keeps its calculation order and compounding.
- A stored tax entry the editor cannot read is kept on every save: an edit is refused naming
  it, and removing it on the page lets the next save through.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx
import psycopg2
import pytest

from celerp.tax_regimes import default_line_taxes, get_regime, line_tax
from celerp_docs.doc_money import draft_route
from test_helpers import tax_list_body
from ui.i18n import t

from .conftest import _API_LIMITS, set_session_cookies
from .test_demo_items_link import _seed_demo_items
from .test_reserved_conflict_modal import _picker_add

pytestmark = pytest.mark.browser

# The India rows a company set up before IGST 18% became the default still holds.
_INDIA_BEFORE = [
    {"name": "CGST 9%", "rate": 9.0, "tax_type": "both", "is_default": True},
    {"name": "SGST 9%", "rate": 9.0, "tax_type": "both", "is_default": True},
    {"name": "IGST 18%", "rate": 18.0, "tax_type": "both", "is_default": False},
    {"name": "Exempt", "rate": 0.0, "tax_type": "both", "is_default": False},
]
_VAT_WHOLE = line_tax(next(tax for tax in get_regime("TH")["taxes"] if tax["name"] == "VAT 7%"),
                      dt.date.today(), "sales")


def _default_factor(country: str) -> float:
    """What an invoice line of a company newly set up in ``country`` costs per unit of price."""
    taxes = default_line_taxes(get_regime(country)["taxes"], "invoice", dt.date.today(), doc=None)
    return 1 + sum(tax["rate"] for tax in taxes) / 100


@contextmanager
def _demo_company(api_server, ui_server, api, country: str, taxes: list[dict] | None = None):
    """A new company in `country` holding the demo items: (API client, UI client, token, items)."""
    r = api.post("/companies", json={"name": f"Tax {country} {uuid.uuid4().hex[:6]}"})
    assert r.status_code in (200, 201), r.text
    token = r.json()["access_token"]
    with httpx.Client(base_url=api_server, headers={"Authorization": f"Bearer {token}"}, timeout=10,
                      limits=_API_LIMITS) as company, \
            httpx.Client(base_url=ui_server, cookies={"celerp_token": token}, timeout=30) as ui:
        # The company's country, then Update localization adds that country's taxes.
        r = company.patch("/companies/me", json={"settings": {"country": country}})
        assert r.status_code == 200, r.text
        r = company.post("/settings/taxes/localization/preview")
        assert r.status_code == 200, r.text
        r = company.post("/settings/taxes/localization/confirm",
                         json={"binding": r.json()["fingerprint"], "idempotency_key": uuid.uuid4().hex})
        assert r.status_code == 200, r.text
        if taxes is not None:
            r = company.patch("/companies/me/taxes",
                              json=tax_list_body(company.get("/companies/me/taxes").json(), taxes))
            assert r.status_code == 200, r.text
        _seed_demo_items(company)
        items = company.get("/items", params={"filter": "demo", "limit": 500}).json()["items"]
        assert items, "no demo items were seeded"
        yield company, ui, token, items


def _taxed_once(doc: dict, factor: float) -> None:
    subtotal, total = float(doc["subtotal"]), float(doc["total"])
    assert subtotal > 0, doc
    assert abs(total - round(subtotal * factor, 2)) < 0.01 * len(doc["line_items"]), (
        subtotal, total, doc.get("doc_taxes"), [line.get("taxes") for line in doc["line_items"]])


def _codes(line: dict) -> list[str]:
    return [tax["code"] for tax in line.get("taxes") or []]


@pytest.mark.parametrize(("country", "taxes", "factor"),
                         [("AU", None, _default_factor("AU")), ("IN", None, _default_factor("IN")),
                          ("IN", _INDIA_BEFORE, 1.18)])
def test_from_items_invoice_total_is_subtotal_plus_default_rate(api_server, ui_server, api, country, taxes, factor):
    with _demo_company(api_server, ui_server, api, country, taxes) as (company, ui, _, items):
        r = ui.post("/docs/from-items/new", data={"selected": [i["id"] for i in items]})
        assert r.status_code == 204, r.text
        doc = company.get(f"/docs/{r.headers['HX-Redirect'].rsplit('/', 1)[-1]}").json()
    _taxed_once(doc, factor)
    if taxes is not None:
        assert {tuple(_codes(line)) for line in doc["line_items"]} == {("CGST 9%", "SGST 9%")}


@pytest.mark.parametrize(("country", "shown"), [("IN", True), ("TH", False)])
def test_the_editor_of_a_company_offering_igst_explains_it(api_server, ui_server, api, country, shown):
    from ui.i18n import t

    with _demo_company(api_server, ui_server, api, country) as (company, ui, _, items):
        r = ui.post("/docs/from-items/new", data={"selected": [items[0]["id"]]})
        assert r.status_code == 204, r.text
        html = ui.get(r.headers["HX-Redirect"]).text
    assert (t("documents.igst_note") in html) is shown


def _whole_draft(company, item: dict) -> str:
    r = company.post("/docs", json={
        "doc_type": "invoice", "status": "draft", "doc_taxes": [_VAT_WHOLE],
        "line_items": [{"description": item["name"], "entity_id": item["id"], "quantity": 1,
                        "unit_price": 100.0}]})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def test_every_way_to_add_a_line_to_a_draft_taxed_as_a_whole_adds_no_line_tax(api_server, ui_server, api):
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, _, items):
        added = items[1:4]
        doc_id = _whole_draft(company, items[0])
        r = ui.post("/docs/from-items/add", data={"selected": [added[0]["id"]], "target_id": doc_id})
        assert r.status_code == 204, r.text
        r = ui.post("/api/items/send-to", data={"selected": [added[1]["id"]], "send_to_doc_type": "invoice",
                                                "send_to_target": doc_id})
        assert r.status_code == 204, r.text
        r = company.post(f"/docs/{doc_id}/scan", json={"barcode": added[2]["sku"]})
        assert r.status_code == 200 and r.json()["scanned"] == 1, r.text
        doc = company.get(f"/docs/{doc_id}").json()

        memo = company.post("/docs", json={"doc_type": "memo", "status": "draft", "doc_taxes": [_VAT_WHOLE],
                                           "line_items": []}).json()["id"]
        r = ui.post("/api/items/send-to", data={"selected": [added[0]["id"]], "send_to_doc_type": "memo",
                                                "send_to_target": memo})
        assert r.status_code == 204, r.text
        memo_doc = company.get(f"/docs/{memo}").json()

    assert len(doc["line_items"]) == 4, doc["line_items"]
    assert [_codes(line) for line in doc["line_items"]] == [[]] * 4
    assert [tax["code"] for tax in doc["doc_taxes"]] == ["VAT 7%"]
    _taxed_once(doc, 1.07)
    assert [_codes(line) for line in memo_doc["line_items"]] == [[]]


def _saved(company, doc_id: str, lines: int) -> dict:
    for _ in range(120):
        doc = company.get(f"/docs/{doc_id}").json()
        if len(doc.get("line_items") or []) == lines:
            return doc
        time.sleep(0.25)
    raise AssertionError(f"the editor did not save {lines} lines: {doc.get('line_items')}")


@pytest.mark.parametrize(("country", "taxes", "doc_taxes", "line_codes", "factor"), [
    ("TH", None, [_VAT_WHOLE], [], 1.07),
    ("TH", None, [], ["VAT 7%"], 1.07),
    ("IN", _INDIA_BEFORE, [], ["CGST 9%", "SGST 9%"], 1.18),
])
def test_a_line_picked_in_the_editor_is_taxed_once(page, api_server, ui_server, api, country, taxes, doc_taxes,
                                                   line_codes, factor):
    with _demo_company(api_server, ui_server, api, country, taxes) as (company, _, token, items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "doc_taxes": doc_taxes,
                                        "line_items": []})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        ctx = page.context.browser.new_context(base_url=ui_server)
        try:
            set_session_cookies(ctx, token)
            ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
            tab = ctx.new_page()
            tab.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
            _picker_add(tab, items[0]["sku"])
            doc = _saved(company, doc_id, 1)
        finally:
            ctx.close()
    assert _codes(doc["line_items"][0]) == line_codes
    _taxed_once(doc, factor)


_LEVY = {"code": "Levy 5%", "rate": 5.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}
# Listed levy first: the company's saved calculation order, not the list, puts VAT first.
_COMPOUND_AFTER_VAT = [
    {"name": "Levy 10%", "rate": 10.0, "tax_type": "both", "is_default": True, "is_compound": True,
     "default_order": 1},
    {"name": "VAT 5%", "rate": 5.0, "tax_type": "both", "is_default": True, "is_compound": False,
     "default_order": 0},
]


def _add_line(path: str, page, ui_server, company, ui, token: str, doc_id: str, item: dict) -> None:
    """Add `item` to the draft by `path`: from items, send to (a purchase order's reorder line for
    "reorder"), scan, a CSV import on the document page, the editor's line picker, or the editor's
    empty new line ("add_line", $100)."""
    if path == "from_items":
        r = ui.post("/docs/from-items/add", data={"selected": [item["id"]], "target_id": doc_id})
        assert r.status_code == 204, r.text
    elif path in ("send_to", "reorder"):
        if path == "reorder":
            r = company.patch(f"/items/{item['id']}", json={"fields_changed": {"reorder_qty": {
                "old": item.get("reorder_qty"), "new": 1}}})
            assert r.status_code == 200, r.text
        r = ui.post("/api/items/send-to", data={
            "selected": [item["id"]], "send_to_target": doc_id,
            "send_to_doc_type": "purchase_order" if path == "reorder" else "invoice"})
        assert r.status_code == 204, r.text
    elif path == "scan":
        r = company.post(f"/docs/{doc_id}/scan", json={"barcode": item["sku"]})
        assert r.status_code == 200 and r.json()["scanned"] == 1, r.text
    elif path == "csv":
        r = ui.post(f"/docs/{doc_id}/items/csv", files={"file": ("lines.csv", f"sku,quantity\n{item['sku']},1\n")})
        assert r.status_code == 200 and r.json()["imported"] == 1, r.text
    else:
        lines = len(company.get(f"/docs/{doc_id}").json().get("line_items") or [])
        ctx = page.context.browser.new_context(base_url=ui_server)
        try:
            set_session_cookies(ctx, token)
            ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
            tab = ctx.new_page()
            tab.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
            if path == "add_line":
                tab.wait_for_selector("#doc-total", timeout=8000)
                tab.evaluate("celerpAddLine()")
                price = tab.locator("table.doc-lines tbody tr").last.locator('[data-name="unit_price"]')
                price.fill("100")
                price.dispatch_event("input")
                price.dispatch_event("blur")
            else:
                _picker_add(tab, item["sku"])
            _saved(company, doc_id, lines + 1)
        finally:
            ctx.close()


def _each_line_at_100(company, doc_id: str) -> dict:
    """The draft with every line set to one unit at $100, its taxes kept as they are."""
    doc = company.get(f"/docs/{doc_id}").json()
    lines = [{**line, "quantity": 1, "unit_price": 100.0, "line_total": 100.0} for line in doc["line_items"]]
    r = company.patch(f"/docs/{doc_id}", json={"fields_changed": {"line_items": {"new": lines}},
                                              "expected_version": doc["version"]})
    assert r.status_code == 200, r.text
    return company.get(f"/docs/{doc_id}").json()


@pytest.mark.parametrize("path", ["from_items", "send_to", "scan", "csv", "picker"])
def test_a_document_wide_levy_leaves_vat_on_a_line_added_next_to_it(page, api_server, ui_server, api, path):
    """A draft with a $100 line taxed VAT 7% and a document-wide 5% levy: a $100 item added to it
    still takes VAT 7%, so VAT is $14, the levy $10 and the total $224 (not $217)."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, token, items):
        r = company.post("/docs", json={
            "doc_type": "invoice", "status": "draft", "doc_taxes": [_LEVY],
            "line_items": [{"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1,
                            "unit_price": 100.0, "taxes": [{**_VAT_WHOLE, "amount": 7.0}]}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        _add_line(path, page, ui_server, company, ui, token, doc_id, items[1])
        doc = _each_line_at_100(company, doc_id)
    assert [_codes(line) for line in doc["line_items"]] == [["VAT 7%"], ["VAT 7%"]]
    assert [tax["code"] for tax in doc["doc_taxes"]] == ["Levy 5%"]
    assert (float(doc["subtotal"]), float(doc["total"])) == (200.0, 224.0)


@pytest.mark.parametrize("change", [{"rate": 8.0}, {"is_compound": True}, {"name": "VAT 8%", "rate": 8.0}],
                         ids=["rate", "compound", "renamed"])
@pytest.mark.parametrize("path", ["from_items", "send_to", "reorder", "scan", "picker", "add_line"])
def test_a_tax_changed_in_settings_is_not_charged_again_on_a_draft_that_holds_it(page, api_server, ui_server, api,
                                                                                 path, change):
    """A draft with a $100 line and VAT 7% charged as a whole; the company then changes VAT 7% to
    8% (or to compound, or replaces it with VAT 8%). A $100 line added to the draft takes no VAT of
    its own: the document's VAT 7% covers it, $14, total $214 (not $222 with VAT on the line again)."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, token, items):
        doc_type = "purchase_order" if path == "reorder" else "invoice"
        r = company.post("/docs", json={
            "doc_type": doc_type, "status": "draft", "doc_taxes": [_VAT_WHOLE],
            "line_items": [{"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1,
                            "unit_price": 100.0}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        for kind in ("taxes", "purchasing-taxes"):
            current = company.get(f"/companies/me/{kind}").json()
            # A new rate replaces the row's versions with one open version at that rate.
            taxes = [{**{k: v for k, v in tax.items() if not ("rate" in change and k == "versions")}, **change}
                     if tax["name"] == "VAT 7%" else tax for tax in current]
            # Purchasing taxes the company never saved mirror its sales taxes, already changed.
            assert any(tax["name"] == change.get("name", "VAT 7%") and tax["is_default"] for tax in taxes), taxes
            r = company.patch(f"/companies/me/{kind}", json=tax_list_body(current, taxes))
            assert r.status_code == 200, r.text
        _add_line(path, page, ui_server, company, ui, token, doc_id, items[1])
        doc = _each_line_at_100(company, doc_id)
    assert [_codes(line) for line in doc["line_items"]] == [[], []]
    assert [(tax["code"], float(tax["rate"])) for tax in doc["doc_taxes"]] == [("VAT 7%", 7.0)]
    assert (float(doc["subtotal"]), float(doc["total"])) == (200.0, 214.0)


def _mixed_draft(company, items: list[dict]) -> str:
    """A draft charging a 5% levy as a whole, with a $100 line taxed VAT 7% and a $100 line with no
    tax of its own."""
    r = company.post("/docs", json={
        "doc_type": "invoice", "status": "draft", "doc_taxes": [_LEVY],
        "line_items": [{"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1,
                        "unit_price": 100.0, "taxes": [{**_VAT_WHOLE, "amount": 7.0}]},
                       {"description": items[1]["name"], "entity_id": items[1]["id"], "quantity": 1,
                        "unit_price": 100.0, "taxes": []}]})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


_EVERY_PATH = ["from_items", "send_to", "scan", "csv", "picker", "add_line"]


@pytest.mark.parametrize("path", _EVERY_PATH)
def test_a_line_added_where_the_lines_differ_takes_no_tax_of_its_own(page, api_server, ui_server, api, path):
    """A draft charging a 5% levy as a whole, one $100 line taxed VAT 7% and one with no tax: a
    $100 line added to it takes no tax of its own, never the company default, so VAT is $7, the
    levy $15 and the total $322. Its tax stays for the user to set, also through a save."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, token, items):
        doc_id = _mixed_draft(company, items)
        _add_line(path, page, ui_server, company, ui, token, doc_id, items[2])
        doc = _each_line_at_100(company, doc_id)
    assert [_codes(line) for line in doc["line_items"]] == [["VAT 7%"], [], []]
    assert doc["line_items"][2]["taxes"] is None
    assert (float(doc["subtotal"]), float(doc["total"])) == (300.0, 322.0)


@pytest.mark.parametrize("path", _EVERY_PATH)
def test_a_line_left_for_the_user_shows_its_tax_is_to_be_chosen_after_a_reload(page, api_server, ui_server, api,
                                                                               path):
    """However a line was added where the lines of a draft taxed as a whole differ, the editor
    opened afresh shows "--" for its tax with the hint to choose it, never "No Tax"; a line added
    next to it is left for the user too."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, token, items):
        doc_id = _mixed_draft(company, items)
        _add_line(path, page, ui_server, company, ui, token, doc_id, items[2])
        ctx, tab = _editor(page, ui_server, token, doc_id)
        try:
            rows = tab.locator("table.doc-lines tbody tr")
            shown = rows.nth(2).locator('[data-name="tax_select"]').evaluate(
                "s => [s.selectedOptions[0].text, s.title]")
            tab.evaluate("celerpAddLine()")
            after = rows.last.locator('[data-name="tax_select"]').evaluate("s => s.selectedOptions[0].text")
        finally:
            ctx.close()
    assert shown == ["--", "Choose this line's tax: the document is taxed as a whole, so no default tax was added"]
    assert after == "--"


def _editor(page, ui_server, token: str, doc_id: str):
    """A fresh signed-in tab on the draft's editor, its totals drawn."""
    ctx = page.context.browser.new_context(base_url=ui_server)
    set_session_cookies(ctx, token)
    ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
    tab = ctx.new_page()
    tab.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
    tab.wait_for_selector("#doc-total", timeout=8000)
    return ctx, tab


def test_the_editor_asks_for_the_tax_of_a_line_added_where_the_lines_differ(page, api_server, ui_server, api):
    """Where the lines of a draft taxed as a whole carry different taxes, a line added in the editor
    shows "--" for its tax, with a hint to choose it."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, _, token, items):
        doc_id = _mixed_draft(company, items)
        ctx, tab = _editor(page, ui_server, token, doc_id)
        try:
            tab.evaluate("celerpAddLine()")
            sel = tab.locator("table.doc-lines tbody tr").last.locator('[data-name="tax_select"]')
            shown = sel.evaluate("s => [s.selectedOptions[0].text, s.title]")
        finally:
            ctx.close()
    assert shown == ["--", "Choose this line's tax: the document is taxed as a whole, so no default tax was added"]


def test_the_editor_leaves_a_line_added_next_to_a_line_still_to_set_to_the_user(page, api_server, ui_server, api):
    """A draft taxed as a whole whose only line has its tax still to be set: a line added in the
    editor shows "--" too, never "No Tax" copied from it, and a save keeps both to be set."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, _, token, items):
        r = company.post("/docs", json={
            "doc_type": "invoice", "status": "draft", "doc_taxes": [_LEVY],
            "line_items": [{"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1,
                            "unit_price": 100.0, "taxes": None}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        ctx, tab = _editor(page, ui_server, token, doc_id)
        try:
            tab.evaluate("celerpAddLine()")
            row = tab.locator("table.doc-lines tbody tr").last
            shown = row.locator('[data-name="tax_select"]').evaluate("s => s.selectedOptions[0].text")
            price = row.locator('[data-name="unit_price"]')
            price.fill("100")
            price.dispatch_event("input")
            price.dispatch_event("blur")
            _saved(company, doc_id, 2)
        finally:
            ctx.close()
        doc = company.get(f"/docs/{doc_id}").json()
    assert shown == "--"
    assert [line["taxes"] for line in doc["line_items"]] == [None, None]
    assert (float(doc["subtotal"]), float(doc["total"])) == (200.0, 210.0)


_LEVY_COMPOUND = {"code": "Levy 10%", "rate": 10.0, "amount": 0, "order": 1, "is_compound": True, "label": ""}


def _stored(tax: dict) -> dict:
    return {key: tax[key] for key in ("code", "rate", "order", "is_compound")}


def test_a_tax_picked_for_a_line_keeps_its_calculation(page, api_server, ui_server, api):
    """Picking the compound 10% levy (calculated second) for a $100 line stores it compound and
    second, as the company saved it, never as a plain first tax."""
    with _demo_company(api_server, ui_server, api, "TH", _COMPOUND_AFTER_VAT) as (company, _, token, items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "line_items": [
            {"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1, "unit_price": 100.0,
             "taxes": []}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        ctx, tab = _editor(page, ui_server, token, doc_id)
        try:
            sel = tab.locator("table.doc-lines tbody tr").first.locator('[data-name="tax_select"]')
            sel.select_option("Levy 10%|10.0")
            sel.dispatch_event("blur")
            for _ in range(120):
                taxes = company.get(f"/docs/{doc_id}").json()["line_items"][0].get("taxes") or []
                if taxes:
                    break
                time.sleep(0.25)
        finally:
            ctx.close()
    assert [_stored(tax) for tax in taxes] == [_stored(_LEVY_COMPOUND)]


def test_a_line_added_in_the_editor_copies_the_lines_taxes_whole(page, api_server, ui_server, api):
    """A draft charging VAT 5% as a whole with a line taxed the compound 10% levy (calculated
    second): a line added in the editor takes that levy compound and second, as the line holds it."""
    vat = {"code": "VAT 5%", "rate": 5.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}
    with _demo_company(api_server, ui_server, api, "TH", _COMPOUND_AFTER_VAT) as (company, ui, token, items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "doc_taxes": [vat], "line_items": [
            {"description": items[0]["name"], "entity_id": items[0]["id"], "quantity": 1, "unit_price": 100.0,
             "taxes": [_LEVY_COMPOUND]}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        _add_line("add_line", page, ui_server, company, ui, token, doc_id, items[1])
        doc = company.get(f"/docs/{doc_id}").json()
    assert [[_stored(tax) for tax in line["taxes"]] for line in doc["line_items"]] == [[_stored(_LEVY_COMPOUND)]] * 2


@pytest.mark.parametrize("path", ["from_items", "picker"])
def test_a_new_line_is_taxed_in_the_companys_calculation_order(page, api_server, ui_server, api, path):
    """VAT 5% (order 0) and a compound 10% levy (order 1), listed levy first: a $100 line is taxed
    VAT $5 then levy $10.50, total $115.50 (not $115)."""
    with _demo_company(api_server, ui_server, api, "TH", _COMPOUND_AFTER_VAT) as (company, ui, token, items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "line_items": []})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        _add_line(path, page, ui_server, company, ui, token, doc_id, items[0])
        doc = _each_line_at_100(company, doc_id)
    assert sorted(_codes(doc["line_items"][0])) == ["Levy 10%", "VAT 5%"]
    assert (float(doc["subtotal"]), float(doc["total"])) == (100.0, 115.5)


@pytest.mark.parametrize(("removed", "line_codes", "factor"), [(False, [], 1.09), (True, ["CGST 9%", "SGST 9%"], 1.18)])
def test_the_editor_gives_a_new_line_the_defaults_once_the_document_taxes_are_removed(
        page, api_server, ui_server, api, removed, line_codes, factor):
    """A company with CGST 9% and SGST 9% as defaults, on an empty draft charging CGST 9% as a
    whole: a line picked in the editor takes no tax of its own, so CGST is charged once, and both
    defaults once CGST is removed on the page."""
    cgst = {"code": "CGST 9%", "rate": 9.0, "amount": 0, "order": 0, "is_compound": False, "label": ""}
    with _demo_company(api_server, ui_server, api, "IN", _INDIA_BEFORE) as (company, _, token, items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "doc_taxes": [cgst],
                                        "line_items": []})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        ctx = page.context.browser.new_context(base_url=ui_server)
        try:
            set_session_cookies(ctx, token)
            ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
            tab = ctx.new_page()
            tab.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
            if removed:
                tab.wait_for_selector("#doc-taxes-state", state="attached", timeout=8000)
                tab.evaluate("celerpRemoveDocTax(0)")
            _picker_add(tab, items[0]["sku"])
            for _ in range(120):
                doc = _saved(company, doc_id, 1)
                if float(doc["subtotal"]) > 0:
                    break
                time.sleep(0.25)
        finally:
            ctx.close()
    assert sorted(_codes(doc["line_items"][0])) == line_codes
    assert [tax["code"] for tax in doc.get("doc_taxes") or []] == ([] if removed else ["CGST 9%"])
    _taxed_once(doc, factor)


def _store_doc_taxes(company_id: str, doc_id: str, doc_taxes: list, tax: float, total: float) -> None:
    """Write `doc_taxes` straight into the company's draft projection (a document id is unique only
    within its company): no write takes an entry of another shape any more, so this is how a value
    an older version stored reaches the editor."""
    parts = urlsplit(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    conn = psycopg2.connect(host=parts.hostname, port=parts.port, user=parts.username,
                            password=parts.password, dbname=parts.path.lstrip("/"))
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            key = (company_id, doc_id)
            cur.execute("SELECT state FROM projections WHERE company_id = %s AND entity_id = %s", key)
            state = cur.fetchone()[0]
            state.update(doc_taxes=doc_taxes, tax=tax, total=total)
            cur.execute("UPDATE projections SET state = %s WHERE company_id = %s AND entity_id = %s",
                        (json.dumps(state), *key))
    finally:
        conn.close()


def test_the_editor_keeps_a_tax_it_cannot_read_until_it_is_removed(page, api_server, ui_server, api):
    """A $100 draft charging VAT 7% and a "Levy 5%" stored as plain text (tax 12, total 112): a
    quantity change is refused naming the levy and leaves the totals as stored; removing the levy
    on the page saves, and the draft totals 107."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, _, token, _items):
        r = company.post("/docs", json={"doc_type": "invoice", "status": "draft", "doc_taxes": [_VAT_WHOLE],
                                        "line_items": [{"description": "Service", "quantity": 1,
                                                        "unit_price": 100.0}]})
        assert r.status_code in (200, 201), r.text
        doc_id = r.json()["id"]
        _store_doc_taxes(company.get("/companies/me").json()["id"], doc_id,
                         [{**_VAT_WHOLE, "amount": 7.0}, "Levy 5%"], 12.0, 112.0)
        ctx = page.context.browser.new_context(base_url=ui_server)
        try:
            set_session_cookies(ctx, token)
            ctx.route("**/health/system", lambda route: route.fulfill(json={"overall": "ok"}))
            tab = ctx.new_page()
            tab.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
            levy = tab.locator('#doc-stored-tax-rows [data-doc-tax-index="1"]')
            assert "Levy 5%" in levy.text_content()
            qty = tab.locator('#line-body tr').first.locator('[data-name="quantity"]')
            qty.fill("2")
            qty.blur()
            tab.locator(".toast-container .toast--error", has_text="Levy 5%").wait_for(timeout=8000)
            doc = company.get(f"/docs/{doc_id}").json()
            assert (doc["line_items"][0]["quantity"], doc["tax"], doc["total"]) == (1, 12.0, 112.0), doc
            levy.locator("button").click()
            for _ in range(120):
                doc = company.get(f"/docs/{doc_id}").json()
                if len(doc.get("doc_taxes") or []) == 1:
                    break
                time.sleep(0.25)
        finally:
            ctx.close()
    assert [tax["code"] for tax in doc["doc_taxes"]] == ["VAT 7%"]
    assert (float(doc["tax"]), float(doc["total"])) == (7.0, 107.0)


def _issued(company, doc_type: str, quantity: float = 2) -> str:
    """An issued `doc_type` of `quantity` x $100 taxed as a whole at VAT 7%."""
    r = company.post("/docs", json={"doc_type": doc_type, "status": "draft", "doc_taxes": [_VAT_WHOLE],
                                    "line_items": [{"description": "Service", "quantity": quantity,
                                                    "unit_price": 100.0, "receive_as": "expense"}]})
    assert r.status_code in (200, 201), r.text
    doc_id = r.json()["id"]
    r = company.post(f"/docs/{doc_id}/finalize", json={})
    assert r.status_code == 200, r.text
    return doc_id


def test_a_credit_note_keeps_the_tax_of_an_invoice_taxed_as_a_whole(api_server, ui_server, api):
    """A credit note for a $200 invoice charging VAT 7% on the whole (tax 14, total 214) charges that
    VAT too, so crediting one of the two units leaves tax 7 and total 107."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, _, _items):
        r = ui.post(f"/docs/{_issued(company, 'invoice')}/action/create-credit-note")
        assert r.status_code == 204, r.text
        note_id = r.headers["HX-Redirect"].rsplit("/", 1)[-1]
        note = company.get(f"/docs/{note_id}").json()
        # As the page's line editor sends it: the line's total worked out from the new quantity.
        one = [{**line, "quantity": 1, "line_total": float(line["unit_price"])} for line in note["line_items"]]
        r = ui.post(f"/docs/{note_id}/lines", json={
            "line_items": one, "offset": 0, "doc_taxes": note["doc_taxes"], "expected_version": note.get("version")})
        assert r.status_code == 200, r.text
        edited = company.get(f"/docs/{note_id}").json()
    assert [tax["code"] for tax in note["doc_taxes"]] == ["VAT 7%"]
    assert (float(note["tax"]), float(note["total"])) == (14.0, 214.0)
    assert (float(edited["tax"]), float(edited["total"])) == (7.0, 107.0)


def test_a_supplier_credit_note_keeps_the_tax_of_a_bill_taxed_as_a_whole(api_server, ui_server, api):
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, _, _items):
        r = ui.post(f"/docs/{_issued(company, 'bill')}/action/create-supplier-credit-note")
        assert r.status_code == 204, r.text
        note = company.get(f"/docs/{r.headers['HX-Redirect'].rsplit('/', 1)[-1]}").json()
    assert note["doc_type"] == "debit_note"
    assert [tax["code"] for tax in note["doc_taxes"]] == ["VAT 7%"]
    assert (float(note["tax"]), float(note["total"])) == (14.0, 214.0), "the bill's charge is filled in"


def test_a_supplier_credit_note_is_filled_with_the_charges_of_its_bill_and_never_its_goods(api_server, ui_server, api):
    """Goods go back through the bill's return, and a note holding them cannot be issued, so the
    note takes the bill's charges, says so on its page and can be issued as it stands."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, _, _items):
        supplier = company.post("/crm/contacts", json={"name": "Supplier", "contact_type": "vendor"}).json()["id"]
        bill = company.post("/docs", json={"doc_type": "bill", "status": "draft", "contact_id": supplier, "line_items": [
            {"sku": "SCN-GOODS", "name": "Goods", "quantity": 2, "unit_price": 50.0},
            {"description": "Courier fee", "quantity": 1, "unit_price": 25.0, "receive_as": "expense"}]}).json()["id"]
        assert company.post(f"/docs/{bill}/finalize", json={}).status_code == 200
        r = ui.post(f"/docs/{bill}/action/create-supplier-credit-note")
        note_id = r.headers["HX-Redirect"].rsplit("/", 1)[-1]
        note = company.get(f"/docs/{note_id}").json()
        page = ui.get(f"/docs/{note_id}").text
        issued = company.post(f"/docs/{note_id}/finalize", json={})
    assert [(li["description"], float(note["total"])) for li in note["line_items"]] == [("Courier fee", 25.0)]
    assert f'<p class="text-muted">{t("documents.tip_create_supplier_credit_note")}</p>' in page
    assert issued.status_code == 200, issued.text


@pytest.mark.parametrize(("doc_type", "action"), [("invoice", "create-credit-note"),
                                                  ("bill", "create-supplier-credit-note")])
@pytest.mark.parametrize("levy", ["Levy 5%", {"code": "Levy 5%", "rate": "five", "amount": 5.0}])
def test_a_credit_note_is_refused_naming_a_tax_it_cannot_read(api_server, ui_server, api, doc_type, action, levy):
    """An issued $100 document charging VAT 7% and a "Levy 5%" stored in a shape no write takes
    (tax 12, total 112): no credit note is made, and the refusal names the levy rather than leaving
    it out, and says how to get the issued document back to a draft its taxes can be changed on."""
    with _demo_company(api_server, ui_server, api, "TH") as (company, ui, _, _items):
        doc_id = _issued(company, doc_type, quantity=1)
        _store_doc_taxes(company.get("/companies/me").json()["id"], doc_id,
                         [{**_VAT_WHOLE, "amount": 7.0}, levy], 12.0, 112.0)
        r = ui.post(f"/docs/{doc_id}/action/{action}")
        notes = company.get("/docs", params={"doc_type": "credit_note" if doc_type == "invoice" else "debit_note"})
        route = " ".join(t(key) for key in draft_route(company.get(f"/docs/{doc_id}").json()))
    toast = json.loads(r.headers.get("HX-Trigger") or "{}").get("celerpToast") or {}
    assert toast.get("type") == "error", (r.status_code, r.headers)
    assert toast.get("message") == t("documents.err_tax_unreadable_issued", tax="Levy 5%", route=route), toast
    assert notes.json()["items"] == [], notes.text
