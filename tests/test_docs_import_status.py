# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A document's status comes in from the spreadsheet, and only as a status the books can
honour.

Initial conditions: the documents import screen on a company with no opening balance date,
importing through the real batch import. The column mapper suggests the file's ``status``
column for documents and lists, and skips it for inventory, whose status the app manages.

Oracle for every documents row: under "Already in my opening balances" nothing posts and the
document reads the status, paid amount and amount outstanding its file gives; under "Record
it now" the receivable (1120) or payable (2110) equals the document's amount outstanding, and
a document the file says was paid, which names no payment, is refused rather than booked
without one. A status the file's columns cannot back comes in as a draft, and one its amount
outstanding contradicts as the status that amount proves; both are named on the review, before
Import, and on the result. Only an amount outstanding outside 0 to the total refuses its row.
"""
from __future__ import annotations

import csv
import io
import json
import re
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fasthtml.common import to_xml
from sqlalchemy import select
from starlette.requests import Request

import ui.api_client as api_client
from celerp.models.projections import Projection
from celerp.services.money import document_line_amount
from test_import_invariants import stage_dir  # noqa: F401
from test_import_navigation import _ui_request
from test_import_upsert import _Form, _numbered_via, _staged_form
from test_set_aside_older_paths import _net
from ui.i18n import t
from shipped_sources import APP_ROOTS

pytestmark = pytest.mark.asyncio

LOCALES = Path(__file__).resolve().parents[1] / "ui" / "locales"


class _Routes:
    def __init__(self):
        self.get_routes: dict = {}
        self.post_routes: dict = {}

    def get(self, path):
        def deco(fn):
            self.get_routes[path] = fn
            return fn
        return deco

    def post(self, path):
        def deco(fn):
            self.post_routes[path] = fn
            return fn
        return deco


def _screen(monkeypatch, client, auth) -> _Routes:
    from ui.routes import docs_import

    async def _batch(_tok, path, records, upsert=False, fund_choices=None):
        return (await client.post(path, headers=auth["headers"], json={"records": records,
                                                                       "upsert": upsert})).json()

    monkeypatch.setattr(docs_import, "_token", lambda request: "tok")

    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr(api_client, "get_company", AsyncMock(return_value={"id": str(auth["company_id"])}))
    monkeypatch.setattr(docs_import.api, "batch_import", _batch)
    monkeypatch.setattr(docs_import.api, "numbered_ids", _numbered_via(client, auth["headers"]))
    routes = _Routes()
    docs_import.setup_routes(routes)
    return routes


class _Page(Request):
    """A form post on the import page, drawn by the real shell."""

    def __init__(self, form: dict):
        super().__init__({"type": "http", "method": "POST", "path": "/docs/import", "headers": [],
                          "query_string": b""})
        self._posted = form

    async def form(self):
        return self._posted


async def _page_form(csv_text: str, **extra) -> _Page:
    return _Page((await _staged_form("tok", csv_text, **extra))._form)


def _hidden(html: str, prefix: str) -> dict[str, str]:
    return {name: value for name, value in re.findall(
        rf'<input type="hidden" name="({re.escape(prefix)}[^"]*)"[^>]*value="([^"]*)"', html)}


async def _doc(client, auth, number: str) -> dict:
    rows = (await client.get("/docs", headers=auth["headers"], params={"q": number})).json()["items"]
    rows = [r for r in rows if r.get("doc_number") == number or r.get("ref_id") == number]
    if not rows:
        return {}
    return (await client.get(f"/docs/{rows[0]['id']}", headers=auth["headers"])).json()


async def _posted_for(session, auth, doc_id: str) -> int:
    session.expire_all()
    rows = (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry",
        Projection.entity_id.like(f"je:auto:{doc_id}%")))).scalars().all()
    return sum(1 for p in rows if (p.state or {}).get("status") == "posted")


async def _confirm(routes, csv_text: str, **form) -> str:
    return to_xml(await routes.post_routes["/docs/import/confirm"](await _staged_form("tok", csv_text, **form)))


# N1: the app's own documents template comes back with its status


async def test_reimporting_the_documents_template_keeps_its_status(client, session, auth, monkeypatch):
    """RED before the change: the mapper skipped every ``status`` column, so the template's
    invoice came back as a draft."""
    from ui.routes.csv_import import stash_import_csv

    routes = _screen(monkeypatch, client, auth)
    template = (await routes.get_routes["/docs/import/template"](None)).body.decode()
    number = next(csv_row for csv_row in template.splitlines()[1:]).split(",")[1]

    async def _staged(token, form, known=()):
        return [dict(r) for r in csv.DictReader(io.StringIO(template))], \
            await stash_import_csv(token, template), None

    monkeypatch.setattr("ui.routes.csv_import.stage_tabular_upload", _staged)
    mapping_page = to_xml(await routes.post_routes["/docs/import/preview"](await _page_form("")))
    mapping = _hidden(mapping_page, "map__")
    assert mapping["map__status"] == "status", mapping

    csv_ref = _hidden(mapping_page, "csv_ref")["csv_ref"]
    review = to_xml(await routes.post_routes["/docs/import/mapped"](
        _Page({**mapping, "csv_ref": csv_ref})))
    staged = _hidden(review, "csv_ref")["csv_ref"]
    result = to_xml(await routes.post_routes["/docs/import/confirm"](_Form({"csv_ref": staged})))
    assert "flash--error" not in result, result

    doc = await _doc(client, auth, number)
    assert doc.get("status") == "awaiting_payment", doc
    assert float(doc["amount_outstanding"]) == float(doc["total"]) > 0, doc
    assert await _net(session, auth, "1120", prefix="je:") == float(doc["total"])


# N2: inventory still skips and strips its status; lists map theirs


async def test_inventory_mapper_still_skips_and_strips_status(stage_dir):  # noqa: F811
    from celerp.importers.tabular import MAPPING_SKIP, apply_column_mapping

    with patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[])), \
         patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})):
        r = await _ui_request("POST", "/inventory/import/preview",
                              files={"csv_file": ("stock.csv", io.BytesIO(b"Name,Status,Qty\nBasket,sold,4\n"),
                                                  "text/csv")})
    assert r.status_code == 200, r.text
    mapping = _hidden(r.text, "map__")
    assert mapping["map__Status"] == MAPPING_SKIP, mapping
    remapped, cols = apply_column_mapping(mapping, "Name,Status,Qty\nBasket,sold,4\n")
    assert "Status" not in cols and "status" not in cols and "sold" not in remapped, remapped


async def test_lists_mapper_maps_status(stage_dir):  # noqa: F811
    r = await _ui_request("POST", "/lists/import/preview",
                          files={"csv_file": ("lists.csv", io.BytesIO(b"ref_id,status,total\nL-1,sent,10\n"),
                                              "text/csv")})
    assert r.status_code == 200, r.text
    assert _hidden(r.text, "map__")["map__status"] == "status"


# N3: settled and finalized statuses keep the books consistent under both treatments


_HEAD = "doc_type,doc_number,date,contact_name,status,total,amount_outstanding,line_stone_type,line_qty,line_total_price\n"
_CONTROL = {"invoice": "1120", "bill": "2110"}


def _row(doc_type, number, status, outstanding, total=100):
    return f"{doc_type},{number},2026-03-01,Acme Corp,{status},{total},{outstanding},Service,1,{total}\n"


@pytest.mark.parametrize("doc_type", ["invoice", "bill"])
@pytest.mark.parametrize("status,outstanding,paid", [("paid", "0", 100.0), ("paid", "", 100.0),
                                                     ("partial", "40", 60.0)])
async def test_a_settled_document_already_in_the_opening_balances_posts_nothing(
        client, session, auth, monkeypatch, doc_type, status, outstanding, paid):
    routes = _screen(monkeypatch, client, auth)
    number = f"S-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, number, status, outstanding),
                          **{f"treatment:{doc_type}:{number}": "opening_balances"})
    assert "flash--error" not in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == status, doc
    assert float(doc["amount_paid"]) == paid and float(doc["amount_outstanding"]) == 100.0 - paid, doc
    assert await _posted_for(session, auth, doc["id"]) == 0
    assert await _net(session, auth, _CONTROL[doc_type], prefix="je:") == 0.0


@pytest.mark.parametrize("doc_type", ["invoice", "bill"])
@pytest.mark.parametrize("status,outstanding", [("paid", "0"), ("partial", "40")])
async def test_a_settled_document_recorded_now_is_refused_for_naming_no_payment(
        client, session, auth, monkeypatch, doc_type, status, outstanding):
    """RED before the change: a paid invoice recorded now left its whole total open on 1120
    while the document read paid."""
    routes = _screen(monkeypatch, client, auth)
    number = f"R-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, number, status, outstanding),
                          **{f"treatment:{doc_type}:{number}": "record_now"})
    assert t("doc_import.settled_record_now", number=number, status=status) in html, html
    assert await _doc(client, auth, number) == {}
    assert await _net(session, auth, _CONTROL[doc_type], prefix="je:") == 0.0


async def test_a_paid_invoice_with_no_treatment_is_refused_as_recorded_now(client, session, auth, monkeypatch):
    """An invoice left at ``--`` is recorded now, so the same refusal holds."""
    routes = _screen(monkeypatch, client, auth)
    number = f"N-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row("invoice", number, "paid", "0"))
    assert t("doc_import.settled_record_now", number=number, status="paid") in html, html
    assert await _doc(client, auth, number) == {}


@pytest.mark.parametrize("doc_type,treatment", [("invoice", "record_now"), ("invoice", "opening_balances"),
                                                ("bill", "opening_balances")])
@pytest.mark.parametrize("outstanding", ["100", ""])
async def test_an_open_document_leaves_exactly_its_outstanding(
        client, session, auth, monkeypatch, doc_type, treatment, outstanding):
    """RED before the change: a blank amount outstanding was read as 0, so an invoice booked
    now held 100 on 1120 while reading nothing owed."""
    routes = _screen(monkeypatch, client, auth)
    number = f"O-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, number, "awaiting_payment", outstanding),
                          **{f"treatment:{doc_type}:{number}": treatment})
    assert "flash--error" not in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == "awaiting_payment" and float(doc["amount_outstanding"]) == 100.0, doc
    assert float(doc.get("amount_paid") or 0) == 0.0, doc
    held = await _net(session, auth, _CONTROL[doc_type], prefix="je:")
    if treatment == "opening_balances":
        assert held == 0.0 and await _posted_for(session, auth, doc["id"]) == 0
    else:
        assert held == 100.0


async def test_a_void_document_imports_void_and_posts_nothing(client, session, auth, monkeypatch):
    routes = _screen(monkeypatch, client, auth)
    number = f"V-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row("invoice", number, "void", ""))
    assert "flash--error" not in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == "void", doc
    assert await _posted_for(session, auth, doc["id"]) == 0


async def _review(csv_text: str, form=None) -> str:
    from ui.routes import docs_import

    return to_xml(await docs_import._review_fields("tok", list(csv.DictReader(io.StringIO(csv_text))), form))


@pytest.mark.parametrize("doc_type,status", [("invoice", "received"), ("invoice", "cancelled"),
                                             ("bill", "received"), ("bill", "partially_received")])
@pytest.mark.parametrize("outstanding", ["", "0"])
async def test_a_status_the_file_cannot_back_comes_in_as_a_draft_and_is_named(
        client, session, auth, monkeypatch, doc_type, status, outstanding):
    """RED before the change: the document was refused, after Import was pressed. An unknown status
    is never read from the amount outstanding: a cancelled invoice owing 0 was not paid."""
    from ui.components.table import display_enum

    routes = _screen(monkeypatch, client, auth)
    number = f"U-{uuid.uuid4().hex[:6]}"
    csv_text = _HEAD + _row(doc_type, number, status, outstanding)
    flag = t("docs_import.status_as_draft", number=number, status=display_enum(status))
    review = await _review(csv_text)
    assert flag in review and f"treatment:{doc_type}:{number}" not in review, review
    html = await _confirm(routes, csv_text)
    assert "import-card--error" not in html and flag in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == "draft" and float(doc["total"]) == 100.0, doc
    assert await _posted_for(session, auth, doc["id"]) == 0
    assert await _net(session, auth, _CONTROL[doc_type], prefix="je:") == 0.0


async def test_a_figure_no_float_keeps_refuses_its_document_naming_it_as_typed(client, session, auth, monkeypatch):
    """A file's figures are read as typed (api.typed_amount): a total of 99999999999999.99 is
    refused for its own document, named as written, never imported as 99999999999999.98; the
    other documents of the file import."""
    routes = _screen(monkeypatch, client, auth)
    bad, good = f"U-{uuid.uuid4().hex[:6]}", f"U-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row("invoice", bad, "draft", "", total="99999999999999.99")
                          + _row("invoice", good, "draft", ""))
    assert bad in html and "99999999999999.99" in html, html
    assert await _doc(client, auth, bad) == {}
    assert (await _doc(client, auth, good)).get("total") == 100


async def test_a_paid_figure_no_float_keeps_refuses_its_document_naming_it(client, session, auth, monkeypatch):
    """The paid figure of a part-paid document is worked out (total less outstanding), so it is
    stored only as it is: 99999999999999.9 less 0.05 is 99999999999999.85, which no float keeps,
    so its document is refused naming the paid figure, never stored as 99999999999999.84. An
    ordinary part-paid invoice of the same file stores its paid figure exactly."""
    routes = _screen(monkeypatch, client, auth)
    bad, good = f"P-{uuid.uuid4().hex[:6]}", f"P-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row("invoice", bad, "partial", "0.05", total="99999999999999.9")
                          + _row("invoice", good, "partial", "234.56", total="1234.56"),
                          **{f"treatment:invoice:{bad}": "opening_balances",
                             f"treatment:invoice:{good}": "opening_balances"})
    assert bad in html and "99999999999999.85" in html and t("label.paid") in html, html
    assert await _doc(client, auth, bad) == {}
    doc = await _doc(client, auth, good)
    assert (doc["amount_paid"], doc["amount_outstanding"]) == (1000.0, 234.56), doc


async def test_a_file_line_carries_every_column_it_names():
    """Each line column of a row reaches its line, read as typed; a row naming only a line total
    gets quantity 1 and nothing it did not name."""
    from ui.routes import docs_import

    full = {"doc_type": "invoice", "doc_number": "L-1", "line_sku": "SKU-1", "line_barcode": "B-1",
            "line_stone_type": "Ruby", "line_weight_ct": "1.5", "line_qty": "2", "line_unit_price": "3.25",
            "line_total_price": "6.5", "line_cost_basis": "4"}
    bare = {"doc_type": "invoice", "doc_number": "L-1", "line_total_price": "7"}
    lines = docs_import._group_documents([full, bare], None)[0][("invoice", "L-1")]["line_items"]
    assert lines == [{"sku": "SKU-1", "barcode": "B-1", "description": "Ruby", "weight": 1.5, "quantity": 2.0,
                      "unit_price": 3.25, "line_total": 6.5, "cost_basis": 4.0},
                     {"quantity": 1.0, "line_total": 7.0}]


# N4: other systems export an open document as "Unpaid" or "Overdue". Overdue is never a
# stored status (it is read from the due date), and both mean the whole total is still owed,
# so both import as awaiting_payment and are checked and booked exactly as it is.


@pytest.mark.parametrize("doc_type,treatment", [("invoice", "record_now"), ("invoice", "opening_balances"),
                                                ("bill", "record_now"), ("bill", "opening_balances")])
@pytest.mark.parametrize("status", ["Unpaid", "Overdue"])
@pytest.mark.parametrize("outstanding", ["100", ""])
async def test_an_unpaid_or_overdue_document_imports_as_awaiting_payment(
        client, session, auth, monkeypatch, doc_type, treatment, status, outstanding):
    """RED before the change: "unpaid" and "overdue" were refused as statuses the file cannot
    back, so a file from another system could not bring its open documents in."""
    routes = _screen(monkeypatch, client, auth)
    number = f"A-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, number, status, outstanding),
                          **{f"treatment:{doc_type}:{number}": treatment})
    assert "flash--error" not in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == "awaiting_payment" and float(doc["amount_outstanding"]) == 100.0, doc
    assert float(doc.get("amount_paid") or 0) == 0.0, doc
    # RED before the change: the file's line total was stored under a key no reader takes, so
    # the line held no amount and a bill booked now was refused for it.
    assert [document_line_amount(li, "USD") for li in doc["line_items"]] == [Decimal("100.00")], doc
    held = await _net(session, auth, _CONTROL[doc_type], prefix="je:")
    # The same document imported as awaiting_payment books exactly as much again.
    control = f"C-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, control, "awaiting_payment", outstanding),
                          **{f"treatment:{doc_type}:{control}": treatment})
    assert "flash--error" not in html, html
    assert await _net(session, auth, _CONTROL[doc_type], prefix="je:") == 2 * held
    if treatment == "opening_balances":
        assert held == 0.0 and await _posted_for(session, auth, doc["id"]) == 0
    else:
        assert abs(held) == 100.0 and await _posted_for(session, auth, doc["id"]) > 0


@pytest.mark.parametrize("doc_type", ["invoice", "bill"])
@pytest.mark.parametrize("status,outstanding,read_as", [
    ("Overdue", "40", "partial"), ("awaiting_payment", "40", "partial"), ("paid", "30", "partial"),
    ("partial", "0", "paid"), ("partial", "100", "awaiting_payment"), ("paid", "100", "awaiting_payment")])
async def test_a_status_its_amount_outstanding_contradicts_takes_the_one_it_proves(
        client, session, auth, monkeypatch, doc_type, status, outstanding, read_as):
    """RED before the change: the document was refused, after Import was pressed. What it still owes
    says which of paid, part paid and unpaid it is."""
    from ui.components.table import display_enum, fmt_money

    routes = _screen(monkeypatch, client, auth)
    number = f"D-{uuid.uuid4().hex[:6]}"
    csv_text = _HEAD + _row(doc_type, number, status, outstanding)
    flag = t("docs_import.status_from_outstanding", number=number, status=display_enum(status.lower()),
             outstanding=fmt_money(Decimal(outstanding), None), total=fmt_money(Decimal(100), None),
             read_as=display_enum(read_as))
    review = await _review(csv_text)
    assert flag in review and f"treatment:{doc_type}:{number}" in review, review
    html = await _confirm(routes, csv_text, **{f"treatment:{doc_type}:{number}": "opening_balances"})
    assert "import-card--error" not in html and flag in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == read_as and float(doc["amount_outstanding"]) == float(outstanding), doc
    assert float(doc.get("amount_paid") or 0) == 100.0 - float(outstanding), doc
    assert await _posted_for(session, auth, doc["id"]) == 0

    # Recorded now, the whole total books when all of it is owed; a payment the file does not date never does.
    now = f"W-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _HEAD + _row(doc_type, now, status, outstanding),
                          **{f"treatment:{doc_type}:{now}": "record_now"})
    booked = abs(await _net(session, auth, _CONTROL[doc_type], prefix="je:"))
    if read_as == "awaiting_payment":
        assert "import-card--error" not in html and booked == 100.0, html
    else:
        assert t("doc_import.settled_record_now", number=now, status=read_as) in html, html
        assert booked == 0.0 and await _doc(client, auth, now) == {}


async def test_a_part_paid_document_that_does_not_say_what_it_owes_comes_in_as_a_draft(
        client, session, auth, monkeypatch):
    """RED before the change: it was refused. Nothing says how much is owed, so nothing is booked."""
    from ui.components.table import display_enum

    routes = _screen(monkeypatch, client, auth)
    number = f"P-{uuid.uuid4().hex[:6]}"
    csv_text = _HEAD + _row("invoice", number, "partial", "")
    flag = t("docs_import.partial_unknown", number=number, status=display_enum("partial"))
    assert flag in await _review(csv_text)
    html = await _confirm(routes, csv_text)
    assert "import-card--error" not in html and flag in html, html
    doc = await _doc(client, auth, number)
    assert doc["status"] == "draft" and float(doc["total"]) == 100.0, doc
    assert await _posted_for(session, auth, doc["id"]) == 0


@pytest.mark.parametrize("outstanding", ["150", "-5"])
async def test_an_impossible_amount_outstanding_refuses_that_document_alone_and_says_so_on_the_review(
        client, auth, monkeypatch, outstanding):
    """RED before the change: the review said nothing about it."""
    routes = _screen(monkeypatch, client, auth)
    bad, good = (f"X-{uuid.uuid4().hex[:6]}" for _ in range(2))
    csv_text = _HEAD + _row("invoice", bad, "partial", outstanding) + _row("invoice", good, "awaiting_payment", "100")
    review = await _review(csv_text)
    assert t("docs_import.left_out", n=1) in review and f"Document {bad} cannot be imported" in review, review
    html = await _confirm(routes, csv_text)
    assert f"Document {bad} cannot be imported" in html, html
    assert await _doc(client, auth, bad) == {}
    assert (await _doc(client, auth, good))["status"] == "awaiting_payment"


@pytest.mark.parametrize("opening,chosen", [(None, ""), ("2026-02-01", ""), ("2026-12-31", "opening_balances")])
async def test_the_review_says_a_paid_document_cannot_be_recorded_now(client, auth, monkeypatch, opening, chosen):
    """RED before the change: the review filled in Record it now for a paid invoice, a choice Import
    then refused."""
    _screen(monkeypatch, client, auth)
    monkeypatch.setattr(api_client, "get_company", AsyncMock(return_value={
        "id": str(auth["company_id"]), "opening_balance_date": opening}))
    paid = await _review(_HEAD + _row("invoice", "Q-1", "paid", "0"))
    assert t("docs_import.settled_choice") in paid, paid
    assert re.findall(r'<option value="([^"]*)" selected', paid) == [chosen], paid
    assert t("docs_import.settled_choice") not in await _review(_HEAD + _row("invoice", "Q-2", "sent", ""))


async def test_every_refusal_reads_in_every_language():
    for key in ("doc_import.status_figures_disagree", "doc_import.settled_record_now"):
        for path in sorted(LOCALES.glob("*.json")):
            assert key in json.loads(path.read_text(encoding="utf-8")), f"{path.name} has no {key}"


@pytest.mark.parametrize("status,kept", [("finalized", True), ("void", True), ("sent", False), ("paid", False)])
async def test_a_list_keeps_a_list_status_and_takes_any_other_as_a_draft(client, auth, monkeypatch, status, kept):
    """RED before the change: a list with a status Celerp does not use was refused, after Import was
    pressed."""
    from ui.components.table import display_enum
    from ui.routes import lists_import

    async def _batch(_tok, path, records, upsert=False, fund_choices=None):
        return (await client.post(path, headers=auth["headers"], json={"records": records,
                                                                       "upsert": upsert})).json()

    monkeypatch.setattr(lists_import, "_token", lambda request: "tok")

    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr(api_client, "get_company", AsyncMock(return_value={"id": str(auth["company_id"])}))
    monkeypatch.setattr(api_client, "batch_import", _batch)
    monkeypatch.setattr(api_client, "numbered_ids", _numbered_via(client, auth["headers"]))
    routes = _Routes()
    lists_import.setup_routes(routes)
    ref = f"L-{uuid.uuid4().hex[:6]}"
    csv_text = f"ref_id,status,total\n{ref},{status},10\n"
    flag = t("docs_import.status_as_draft", number=ref, status=display_enum(status))
    review = to_xml(await lists_import._review_fields("tok", list(csv.DictReader(io.StringIO(csv_text)))))
    html = to_xml(await routes.post_routes["/lists/import/confirm"](await _staged_form("tok", csv_text)))
    rows = (await client.get("/lists", headers=auth["headers"], params={"q": ref})).json()["items"]
    assert "import-card--error" not in html and [r["status"] for r in rows] == [status if kept else "draft"], (html, rows)
    assert (flag in review, flag in html) == (not kept, not kept), (review, html)


async def test_no_importer_stores_a_line_amount_under_a_key_no_reader_takes():
    """Class guard: every reader takes a document line's amount from ``line_total`` (see
    celerp.services.money.document_line_amount), so an importer that writes ``total_price``
    on a line leaves it without an amount. A line is a dict inside a list (a display or a
    comprehension); an order keeps ``total_price``, the document total its reader takes
    (celerp_docs.doc_service)."""
    import ast

    def line_writes(tree: ast.AST):
        for lines in ast.walk(tree):
            if isinstance(lines, (ast.List, ast.ListComp)):
                for d in ast.walk(lines):
                    if isinstance(d, ast.Dict) and any(
                            isinstance(k, ast.Constant) and k.value == "total_price" for k in d.keys):
                        yield d.lineno
        for target in ast.walk(tree):
            if (isinstance(target, ast.Subscript) and isinstance(target.ctx, ast.Store)
                    and isinstance(target.slice, ast.Constant) and target.slice.value == "total_price"):
                yield target.lineno

    root = Path(__file__).resolve().parents[1]
    offenders = sorted({f"{path.relative_to(root)}:{n}"
                        for base in APP_ROOTS
                        for path in sorted((root / base).rglob("*.py")) if "tests" not in path.parts
                        for n in line_writes(ast.parse(path.read_text(encoding="utf-8")))})
    assert offenders == []


@pytest.mark.parametrize("figure", ["12_50", "nan", "1e3", "12,50"])
async def test_a_figure_in_the_file_that_is_no_number_refuses_its_document_naming_it(figure):
    """A non-blank figure that is no money number refuses its document naming it, never read as
    blank (a total of 0, or the whole total owed)."""
    from ui.routes import docs_import

    doc = docs_import._group_documents([{"doc_type": "invoice", "doc_number": "N-1", "total": "100",
                                         "amount_outstanding": figure}], None)[0][("invoice", "N-1")]
    assert f'"{figure}"' in doc["refusal"]
    kept = docs_import._group_documents([{"doc_type": "invoice", "doc_number": "N-2", "total": "1,234.56"}], None)[0]
    assert kept[("invoice", "N-2")]["total"] == 1234.56


@pytest.mark.parametrize("outstanding", [float("nan"), float("inf"), "nan"])
async def test_a_part_paid_document_owing_no_finite_figure_is_refused_naming_it(outstanding):
    """A non-finite amount outstanding, however it reached the grouped data, refuses the document
    naming the amount outstanding, never a 5xx (a NaN cannot be compared)."""
    from ui.routes import docs_import

    data = {"doc_type": "invoice", "doc_number": "L1-2", "total": 100.0, "status": "partial",
            "amount_outstanding": outstanding}
    assert docs_import._settle_owed(data, "partial", None) is None
    assert "L1-2 cannot be imported" in data["refusal"] and "amount outstanding" in data["refusal"], data


# G4: a header total its lines contradict is carried and flagged; a blank one is worked out

_LINES_HEAD = "doc_type,doc_number,date,contact_name,status,total,amount_outstanding,line_stone_type,line_qty,line_total_price\n"


def _two_lines(number: str, total, status="draft", outstanding=""):
    return (f"invoice,{number},2026-03-01,Acme Corp,{status},{total},{outstanding},Service,1,50\n"
            f"invoice,{number},2026-03-01,Acme Corp,{status},{total},{outstanding},Repair,1,30\n")


async def test_a_header_total_its_lines_contradict_is_imported_and_flagged(client, session, auth, monkeypatch):
    """RED before the change: an invoice whose file total is 90 while its lines come to 80 was
    imported at 90 with nothing on the review or the result saying the two disagree."""
    from ui.routes import docs_import
    from ui.components.table import fmt_money

    routes = _screen(monkeypatch, client, auth)
    odd, even, unpriced = (f"T-{uuid.uuid4().hex[:6]}" for _ in range(3))
    csv_text = (_LINES_HEAD + _two_lines(odd, 90) + _two_lines(even, 80)
                + f"invoice,{unpriced},2026-03-01,Acme Corp,draft,70,,Service,1,\n")
    flag = t("docs_import.total_differs", number=odd, total=fmt_money(Decimal("90"), None),
             lines=fmt_money(Decimal("80"), None), difference=fmt_money(Decimal("10"), None))

    review = to_xml(await docs_import._review_fields("tok", list(csv.DictReader(io.StringIO(csv_text)))))
    assert flag in review, review
    html = await _confirm(routes, csv_text)
    assert flag in html, html
    assert even not in review and even not in html and unpriced not in html, html

    assert float((await _doc(client, auth, odd))["total"]) == 90.0
    assert float((await _doc(client, auth, unpriced))["total"]) == 70.0


@pytest.mark.parametrize("status,treatment", [("draft", ""), ("awaiting_payment", "opening_balances")])
async def test_a_document_the_file_gives_no_total_takes_its_lines_flagged(
        client, session, auth, monkeypatch, status, treatment):
    """RED before the change: a blank total was read as 0, so the invoice was imported worth
    nothing (and owing nothing) while its lines came to 80."""
    from ui.routes import docs_import
    from ui.components.table import fmt_money

    routes = _screen(monkeypatch, client, auth)
    number = f"B-{uuid.uuid4().hex[:6]}"
    csv_text = _LINES_HEAD + _two_lines(number, "", status=status)
    flag = t("docs_import.total_from_lines", number=number, lines=fmt_money(Decimal("80"), None))

    review = to_xml(await docs_import._review_fields("tok", list(csv.DictReader(io.StringIO(csv_text)))))
    assert flag in review, review
    html = await _confirm(routes, csv_text, **({f"treatment:invoice:{number}": treatment} if treatment else {}))
    assert "flash--error" not in html and flag in html, html
    doc = await _doc(client, auth, number)
    assert float(doc["total"]) == 80.0, doc
    if status != "draft":
        assert float(doc["amount_outstanding"]) == 80.0, doc


# A line is kept for whatever the file says about it, a stated 0 is a 0, and what was filled in is named


async def test_a_line_with_only_quantity_and_price_or_a_description_is_kept():
    from ui.routes import docs_import

    head = {"doc_type": "invoice", "doc_number": "K-1", "total": "26"}
    docs, notes = docs_import._group_documents([
        {**head, "line_qty": "2", "line_unit_price": "13"},
        {**head, "line_stone_type": "Free sample", "line_qty": "1", "line_unit_price": "0", "line_total_price": "0",
         "line_weight_ct": "0", "line_cost_basis": "0"},
        {**head, "line_qty": "0", "line_total_price": "0"}], None)
    assert docs[("invoice", "K-1")]["line_items"] == [
        {"quantity": 2.0, "unit_price": 13.0},
        {"description": "Free sample", "quantity": 1.0, "unit_price": 0.0, "line_total": 0.0, "weight": 0.0,
         "cost_basis": 0.0}]
    assert notes == {}


async def test_a_quantity_the_file_leaves_out_is_worked_out_or_1_and_named():
    from ui.routes import docs_import

    head = {"doc_type": "invoice", "doc_number": "Q-1", "total": "107"}
    docs, notes = docs_import._group_documents([
        {**head, "line_sku": "A", "line_unit_price": "25", "line_total_price": "100"},
        {**head, "line_sku": "B", "line_total_price": "7"},
        {**head, "line_sku": "C", "line_qty": "3", "line_total_price": "0"}], None)
    assert [line["quantity"] for line in docs[("invoice", "Q-1")]["line_items"]] == [4.0, 1.0, 3.0]
    assert notes == {("invoice", "Q-1"): [t("docs_import.quantity_filled_in", number="Q-1", n=2)]}


@pytest.mark.parametrize("status,outstanding", [("draft", ""), ("awaiting_payment", ""), ("paid", "0")])
async def test_a_document_with_no_amounts_at_all_comes_in_as_a_draft_and_is_named(
        client, session, auth, monkeypatch, status, outstanding):
    from ui.components.table import display_enum
    from ui.routes import docs_import

    routes = _screen(monkeypatch, client, auth)
    number = f"Z-{uuid.uuid4().hex[:6]}"
    csv_text = _LINES_HEAD + f"invoice,{number},2026-03-01,Acme Corp,{status},,{outstanding},Service,1,\n"
    flag = t("docs_import.total_unknown", number=number, status=display_enum("draft"))
    assert flag in to_xml(await docs_import._review_fields("tok", list(csv.DictReader(io.StringIO(csv_text)))))
    html = await _confirm(routes, csv_text)
    assert "flash--error" not in html and flag in html, html
    doc = await _doc(client, auth, number)
    assert (doc["status"], float(doc["total"]), len(doc["line_items"])) == ("draft", 0.0, 1), doc


async def test_an_unpaid_document_with_no_total_takes_what_it_owes(client, session, auth, monkeypatch):
    from ui.components.table import fmt_money

    routes = _screen(monkeypatch, client, auth)
    number = f"O-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _LINES_HEAD + f"invoice,{number},2026-03-01,Acme Corp,unpaid,,80,Service,1,\n")
    assert t("docs_import.total_from_outstanding", number=number, outstanding=fmt_money(Decimal("80"), None)) in html
    doc = await _doc(client, auth, number)
    assert (float(doc["total"]), float(doc["amount_outstanding"])) == (80.0, 80.0), doc
    assert doc["status"] != "draft"


@pytest.mark.parametrize("treatment", ["record_now", "opening_balances"])
async def test_an_issued_document_with_an_unpriced_line_still_comes_in(client, session, auth, monkeypatch, treatment):
    routes = _screen(monkeypatch, client, auth)
    number = f"U-{uuid.uuid4().hex[:6]}"
    html = await _confirm(routes, _LINES_HEAD + f"invoice,{number},2026-03-01,Acme Corp,unpaid,70,,Service,1,\n",
                          **{f"treatment:invoice:{number}": treatment})
    doc = await _doc(client, auth, number)
    assert "flash--error" not in html and "import-card--error" not in html, html
    assert (float(doc["total"]), doc["line_items"][0]["description"]) == (70.0, "Service"), doc
    assert await _posted_for(session, auth, doc["id"]) == (1 if treatment == "record_now" else 0)
