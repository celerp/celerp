# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""The bank page, the bank list and the client's Questions page as rendered HTML: the
drop zone a bank with no statement opens on, the line row, and what Escape does on
every bank input. API answers are mocked; the API is covered in test_bank_statements.py."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import quote
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from celerp.accounting_roles import catalog_refusal
from test_helpers import make_test_token

pytestmark = pytest.mark.asyncio

_BANK = {"id": "b1", "bank_name": "Main Bank", "account_number": "****1234", "currency": "USD", "bank_type": "checking",
         "chart_account_code": "1111", "balance": 0.0, "opening_balance": 0.0, "is_active": True}
_LINE = {"id": "l1", "statement_id": "s1", "line_date": "2026-01-05", "amount": -200.0, "description": "WITHDRAWAL",
         "reference": None, "raw_balance": 800.0, "counterparty_account": "4471", "status": "unmatched",
         "matched_je_ids": [], "client_query": None, "attachments": [],
         "suggestion": {"kind": "post", "account_code": "5100", "source": "history", "reason": "Posted to 5100 twice",
                        "contact_id": None}}
_TABLE = {"groups": [{"key": "SPARSE:WITHDRAWAL:out", "direction": "out", "count": 1, "total": -200.0, "ticked": False,
                      "suggestion": _LINE["suggestion"], "lines": [_LINE]}],
          "summary": {"lines": 1, "open": 1, "posted": 0}, "statements": [
              {"id": "s1", "period_start": "2026-01-01", "statement_date": "2026-01-31", "opening_balance": 1000.0,
               "closing_balance": 800.0, "status": "in_progress"}],
          "suspense_count": 0, "difference": {"amount": 0.0, "notes": []}}
_EMPTY = {"groups": [], "summary": {"lines": 0, "open": 0, "posted": 0}, "statements": [], "suspense_count": 0,
          "difference": {"amount": 0.0, "notes": []}}


_COMPANY = {"id": "c1", "name": "TestCo", "currency": "USD", "settings": {"currency": "USD"}}


@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui", follow_redirects=False) as c:
        yield c


def _api(table):
    return [patch("ui.api_client.get_bank_account", AsyncMock(return_value=_BANK)),
            patch("ui.api_client.get_bank_accounts", AsyncMock(return_value={"items": [_BANK]})),
            patch("ui.api_client.bank_groups", AsyncMock(return_value=table)),
            patch("ui.api_client.get_chart", AsyncMock(return_value={"items": [
                {"code": "5100", "name": "Office expenses", "account_type": "expense", "is_active": True}]})),
            patch("ui.api_client.get_company", AsyncMock(return_value=_COMPANY)),
            patch("ui.routes.reports._get_company", AsyncMock(return_value=_COMPANY))]


async def _get(ui_client, url, table, role="owner"):
    patches = _api(table)
    for p in patches:
        p.start()
    try:
        ui_client.cookies.set("celerp_token", make_test_token(role=role))
        return await ui_client.get(url)
    finally:
        for p in patches:
            p.stop()


async def test_bank_page_empty_state_is_drop_zone(ui_client):
    r = await _get(ui_client, "/accounting/reconcile/bank/b1", _EMPTY)
    assert r.status_code == 200, r.text
    html = r.text
    assert 'type="file"' in html and "Start without a file" in html
    assert 'action="/accounting/reconcile/bank/b1/drop"' in html or 'hx-post="/accounting/reconcile/bank/b1/drop"' in html
    r = await _get(ui_client, "/accounting/reconcile/start", _EMPTY)
    assert r.status_code == 200 and "Main Bank" in r.text


@pytest.mark.parametrize("path", ["start", "bank/b1", "history/b1"])
async def test_every_reconcile_page_lights_reconcile_in_the_side_menu(ui_client, path):
    with patch("ui.api_client.get_bank_reconciliations", AsyncMock(return_value={"items": []})):
        r = await _get(ui_client, f"/accounting/reconcile/{path}", _EMPTY)
    assert r.status_code == 200, r.text
    lit = re.findall(r'<a [^>]*href="([^"]+)"[^>]*nav-link--active', r.text)
    assert lit == ["/accounting/reconcile/start"]


async def test_bank_line_row_shows_the_line_in_full(ui_client):
    r = await _get(ui_client, "/accounting/reconcile/bank/b1?view=questions", _TABLE)
    html = r.text
    for text in ("2026-01-05", "WITHDRAWAL", "-200.00", "4471", "800.00", "Posted to 5100 twice"):
        assert text in html, text
    assert 'name="q"' in html and "view=questions" in html


def _tag(html: str, pattern: str) -> str:
    m = re.search(pattern, html, re.S)
    assert m, pattern
    return m.group(0)


async def test_bank_inputs_leave_on_escape(ui_client):
    """G13: each input of the bank page behaves on Escape as the bank UI table says and
    writes nothing."""
    html = (await _get(ui_client, "/accounting/reconcile/bank/b1", _TABLE)).text
    # Ask the client note panel and the split form close on Escape without sending.
    for panel in (r"<[^>]+data-panel=\"ask\"[^>]*>", r"<form[^>]+data-form=\"split\"[^>]*>"):
        tag = _tag(html, panel)
        assert "celerpRemoveClosest" in tag and "event" in tag, panel
    # The search box and plain selects blur (the page loads the shared Escape script).
    assert "ESC_BLURS" in html or "blur()" in html
    # The Answer and contact pickers are searchable selects, which restore their choice on Escape.
    assert html.count("searchable-select") >= 2
    # The bulk toolbar keeps the selection on Escape.
    assert "bulk-toolbar" in html
    # Nothing on the bank page posts on a key press: every hx-trigger is a click, submit or
    # change (the shell's global search above it reads as you type and writes nothing).
    for trig in re.findall(r'hx-trigger="([^"]+)"', html[html.index('id="bank-body"'):]):
        assert "keyup" not in trig and "keydown" not in trig, trig
    page = (await _get(ui_client, "/accounting/reconcile/bank/b1?preview=j1", _TABLE)).text
    assert 'hx-get="/accounting/reconcile/bank/b1/preview/j1"' in page
    found = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "statements": [{
        "file_id": "f1", "header": {"opening_balance": "1000.00", "closing_balance": "800.00",
                                    "period_start": "2026-01-01", "period_end": "2026-01-31", "currency": "USD"},
        "lines": [_LINE], "tie": {"ok": True}, "blocking": [], "notices": []}]}
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=found)):
        preview = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    cells = re.findall(r"<[^>]+class=\"[^\"]*editable-cell[^\"]*\"[^>]*>", preview)
    assert len(cells) == 4
    for cell in cells:
        assert "celerpCellKey" in cell, cell


async def test_an_import_refusal_shows_on_the_preview_and_keeps_what_was_entered(ui_client):
    """A refused import re-renders the preview with the reason above it and the header
    figures the user typed, so nothing has to be entered again."""
    from ui.api_client import APIError
    edited = {"opening_balance": "1000.00", "closing_balance": "1234.00", "period_start": "2026-01-01",
              "period_end": "2026-01-31"}
    found = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "statements": [{
        "file_id": "f1", "header": {**edited, "currency": "USD"}, "lines": [_LINE], "tie": {"ok": False},
        "blocking": [], "notices": []}]}
    preview = AsyncMock(return_value=found)
    patches = [patch("ui.api_client.import_statement", AsyncMock(side_effect=APIError(
                   409, "A statement already covers 2026-01-01 to 2026-01-31 on this bank."))),
               patch("ui.api_client.statement_preview", preview)]
    for p in patches:
        p.start()
    try:
        ui_client.cookies.set("celerp_token", make_test_token(role="owner"))
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1/import", data={
            "state": json.dumps({"headers": [edited], "column_map": None}), "idempotency_key": "k1"})
    finally:
        for p in patches:
            p.stop()
    assert r.status_code == 200, r.text
    assert "A statement already covers 2026-01-01 to 2026-01-31 on this bank." in r.text
    assert preview.await_args.args[2] == [{"header": edited}]
    assert 'value="1234.00"' in r.text and 'data-testid="statement-preview"' in r.text


def _two_statements(**second) -> dict:
    """A review of two files: the first cannot be imported, the second as ``second`` says."""
    def one(name, end, **more):
        return {"file_id": name, "filename": name, "imported": False, "header": {
            "opening_balance": "1000.00", "closing_balance": "800.00", "period_start": "2026-01-01",
            "period_end": end, "currency": "USD"}, "lines": [_LINE], "tie": {"ok": True}, "blocking": [],
            "notices": [], **more}
    return {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "statements": [
        one("jan.csv", "2026-01-31", blocking=[{"code": "tie_out", "text": "January does not tie."}]),
        one("feb.csv", "2026-02-28", **second)]}


async def test_import_is_offered_while_one_statement_of_several_can_be_imported(ui_client):
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=_two_statements())):
        html = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    assert "jan.csv" in html and "feb.csv" in html and "January does not tie." in html
    assert 'hx-post="/accounting/reconcile/bank/b1/preview/j1/import"' in html
    assert "Statements that cannot be imported yet stay on this page" in html
    # The one left is not importable: no button that could only be refused, and the imported one links to its lines.
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=_two_statements(imported=True))):
        html = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    assert "/preview/j1/import" not in html and "/accounting/reconcile/bank/b1?view=all" in html


async def test_a_partial_import_stays_on_the_review_and_names_the_file_left_out(ui_client):
    imp = AsyncMock(return_value={"bank_id": "b1", "sessions": [{"id": "s2"}],
                                  "refused": [{"filename": "jan.csv", "reason": "January does not tie."}]})
    _signed_in(ui_client)
    state = json.dumps({"headers": [{}, {}], "column_map": None})
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=_two_statements(imported=True))), \
         patch("ui.api_client.import_statement", imp):
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1/import",
                                 data={"state": state, "idempotency_key": "k1"})
    assert r.status_code == 200 and "HX-Redirect" not in r.headers, r.text
    assert "Imported 1 of 2 statements." in r.text and "jan.csv: January does not tie." in r.text


async def test_the_preview_import_button_carries_the_spreadsheet_icon(ui_client):
    """Every spreadsheet import button carries the shared icon (celerp PR #429 round 21:
    the statement preview's Import button lost it when the old reconciliation screen, and
    the browser test that held it, were replaced by this one)."""
    found = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "statements": [{
        "file_id": "f1", "header": {"opening_balance": "1000.00", "closing_balance": "800.00",
                                    "period_start": "2026-01-01", "period_end": "2026-01-31", "currency": "USD"},
        "lines": [_LINE], "tie": {"ok": True}, "blocking": [], "notices": []}]}
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=found)):
        preview = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    btn = _tag(preview, r'<button[^>]+type="submit"[^>]+btn--primary[^>]*>.*?</button>')
    assert 'class="import-icon"' in btn, btn


# ── Dropping a statement and its preview ─────────────────────────────────────

_CSV = ("st.csv", b"Date,Description,Amount\n2026-01-05,FEE,-5.00\n", "text/csv")
_DROP = "/accounting/reconcile/bank/b1/drop"


def _signed_in(ui_client, role: str = "owner") -> None:
    ui_client.cookies.set("celerp_token", make_test_token(role=role))


async def _drop(ui_client, kept: AsyncMock, read: AsyncMock | None = None, **send):
    with patch("ui.api_client.bank_files", kept), \
         patch("ui.api_client.read_statement", read or AsyncMock(return_value={"job_id": "j1"})):
        return await ui_client.post(_DROP, **send)


async def test_a_dropped_statement_is_read_and_the_page_follows_the_reading(ui_client):
    files, read = AsyncMock(return_value={"file_ids": ["f1"]}), AsyncMock(return_value={"job_id": "j1"})
    _signed_in(ui_client)
    r = await _drop(ui_client, files, read, files={"files": _CSV}, data={"idempotency_key": "k1"})
    assert r.status_code == 303 and r.headers["location"] == "/accounting/reconcile/bank/b1?preview=j1"
    assert files.await_args.args[1] == [("st.csv", _CSV[1], "text/csv")]
    assert read.await_args.args[1] == {"file_ids": ["f1"], "bank_id": "b1", "idempotency_key": "k1"}


async def test_a_drop_with_no_file_goes_back_to_the_bank_page_saying_so(ui_client):
    from ui.i18n import t
    files = AsyncMock()
    _signed_in(ui_client)
    r = await _drop(ui_client, files, data={})
    assert r.status_code == 303
    assert r.headers["location"] == "/accounting/reconcile/bank/b1?msg=" + quote(t("bank.err_no_file"), safe="")
    files.assert_not_awaited()
    page = await _get(ui_client, r.headers["location"], _TABLE)
    assert t("bank.err_no_file") in page.text


@pytest.mark.parametrize("signed_in", [False, True])
async def test_a_drop_without_a_session_goes_to_sign_in(ui_client, signed_in):
    """Signed out, nothing is sent; a session the API no longer accepts also signs in again."""
    from ui.api_client import APIError
    files = AsyncMock(side_effect=APIError(401, "expired"))
    if signed_in:
        _signed_in(ui_client)
    r = await _drop(ui_client, files, files={"files": _CSV})
    assert r.status_code == 302 and r.headers["location"] == "/login"
    assert files.await_count == (1 if signed_in else 0)


@pytest.mark.parametrize("refusal", ["st.csv is larger than the limit", "Statement already completed"])
async def test_a_refused_drop_goes_back_to_the_bank_page_with_the_refusal(ui_client, refusal):
    """A file the API will not keep (too large, wrong type) or a reading it refuses reads on
    the bank page, and no reading starts."""
    from ui.api_client import APIError
    read = AsyncMock()
    _signed_in(ui_client)
    r = await _drop(ui_client, AsyncMock(side_effect=APIError(400, refusal)), read, files={"files": _CSV})
    assert r.status_code == 303
    assert r.headers["location"] == "/accounting/reconcile/bank/b1?msg=" + quote(refusal, safe="")
    read.assert_not_awaited()


_UNMAPPED = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "needs_mapping": True,
             "headers": ["Col A", "Col B", "Col C"], "column_map": None,
             "statements": [{"file_id": "f1", "header": {}, "lines": [], "tie": {"ok": False}, "blocking": [],
                             "notices": []}]}


async def test_a_file_whose_columns_are_not_recognised_asks_for_them(ui_client):
    """Each column gets a picker, the preview's state travels with the form and Escape
    leaves for the bank page."""
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=_UNMAPPED)):
        html = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    form = _tag(html, r"<form[^>]+data-testid=\"column-mapper\"[^>]*>")
    assert 'hx-post="/accounting/reconcile/bank/b1/preview/j1"' in form
    assert "celerpGoOnEscape" in form and "/accounting/reconcile/bank/b1" in form
    for column in _UNMAPPED["headers"]:
        assert f'name="map_{column}"' in html
    assert 'name="state"' in html


async def test_named_columns_read_the_file_again_by_them(ui_client):
    """Columns left on ignore are not sent; the file is read again with the named columns
    and nothing is written."""
    preview = AsyncMock(return_value={**_UNMAPPED, "needs_mapping": False})
    _signed_in(ui_client)
    state = json.dumps({"headers": [{"opening_balance": "0.00"}], "column_map": None})
    with patch("ui.api_client.statement_preview", preview), patch("ui.api_client.import_statement") as imp:
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1", data={
            "map_Col A": "date", "map_Col B": "description", "map_Col C": "amount", "map_Col D": "ignore",
            "state": state})
    assert r.status_code == 200, r.text
    assert preview.await_args.args[1:] == ("j1", [{"header": {"opening_balance": "0.00"}}],
                                           {"date": "Col A", "description": "Col B", "amount": "Col C"}, None)
    imp.assert_not_called()


async def test_dates_that_fit_both_ways_are_asked_with_one_button_each_and_the_answer_is_carried(ui_client):
    asked = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "column_map": {"date": "D"}, "reading": None,
             "question": {"kind": "date_order", "date": "03/02/2026", "day": "2026-02-03",
                          "month": "2026-03-02", "file_id": "f1",
                          "refusal": catalog_refusal("bank.date_order_question", filename="feb.csv", date="03/02/2026")},
             "statements": [{"file_id": "f1", "header": {}, "lines": [], "tie": {}, "blocking": [], "notices": []}]}
    preview = AsyncMock(return_value=asked)
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", preview):
        page = await ui_client.get("/accounting/reconcile/bank/b1/preview/j1")
        assert "Day 3, month 2, 2026" in page.text and "Day 2, month 3, 2026" in page.text
        assert "03/02/2026" in page.text and "/import" not in page.text
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1", data={
            "date_order": "day", "file_id": "f1", "state": '{"headers": [{}], "column_map": {"date": "D"}, "reading": null}'})
    assert r.status_code == 200, r.text
    assert preview.await_args.args[1:] == ("j1", [{"header": {}}], {"date": "D"}, {"f1": {"date_order": "day"}})


@pytest.mark.parametrize("field,options,shown,value", [
    ("encoding", {"encodings": {"cp874": "ค่าเช่า", "cp1252": "¤èÒ"}}, "ค่าเช่า (cp874)", "cp874"),
    ("sheet", {"sheets": ["March", "Notes"]}, "March", "March"),
    ("header_row", {"header_lines": [["Statement"], ["Posted", "Value"]]}, "Posted | Value", "1"),
])
async def test_what_a_file_leaves_open_is_chosen_on_the_page_beside_the_files_that_failed(
        ui_client, field, options, shown, value):
    asked = {"job_id": "j1", "bank_id": "b1", "receipts": [], "column_map": None, "reading": {"f0": {"sheet": "A"}},
             "failed_steps": [{"filename": "x.csv", "text": "x.csv holds no lines."}],
             "question": {"kind": "source", "file_id": "f1", **options,
                          "refusal": catalog_refusal("import.err_choose_sheet", file="feb.csv")},
             "statements": [{"file_id": "f1", "header": {}, "lines": [], "tie": {}, "blocking": [], "notices": []}]}
    preview = AsyncMock(return_value=asked)
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", preview):
        page = await ui_client.get("/accounting/reconcile/bank/b1/preview/j1")
        assert shown in page.text and "feb.csv" in page.text and "x.csv holds no lines." in page.text
        assert "/import" not in page.text
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1", data={
            field: value, "file_id": "f1", "state": '{"headers": [{}], "reading": {"f0": {"sheet": "A"}}}'})
    assert r.status_code == 200, r.text
    assert preview.await_args.args[-1] == {"f0": {"sheet": "A"}, "f1": {field: value}}


async def test_the_preview_marks_a_worked_out_amount_and_a_line_left_out(ui_client):
    line = {"line_date": "2026-01-02", "description": "A", "raw_balance": None, "duplicate": False, "probable": False}
    found = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "column_map": None, "reading": None,
             "question": None, "statements": [{
                 "file_id": "f1", "header": {"currency": "USD"}, "tie": {"ok": True}, "blocking": [], "notices": [],
                 "lines": [{**line, "amount": "-20.00", "flags": ["amount_derived"], "ticked": True},
                           {**line, "amount": None, "flags": ["no_amount"], "ticked": False}]}]}
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=found)):
        page = await ui_client.get("/accounting/reconcile/bank/b1/preview/j1")
    assert page.text.count("Worked out from the balances") == 1 and page.text.count("Not imported: no amount") == 1


async def test_the_preview_marks_a_worked_out_opening_balance_and_an_amount_stated_twice(ui_client):
    """The opening balance is shown and marked, and is not carried on as if it had been typed."""
    line = {"line_date": "2026-01-02", "description": "A", "raw_balance": "90.00", "duplicate": False, "probable": False}
    found = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "column_map": None, "reading": None,
             "question": None, "statements": [{
                 "file_id": "f1", "header": {"currency": "USD", "opening_balance": "100.00", "opening_derived": True},
                 "tie": {"ok": True}, "blocking": [], "notices": [],
                 "lines": [{**line, "amount": "-10.00", "flags": ["amount_conflict"], "ticked": True}]}]}
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=found)):
        page = await ui_client.get("/accounting/reconcile/bank/b1/preview/j1")
    assert page.text.count("Worked out from the balances") == 1 and page.text.count("The file states two amounts") == 1
    assert 'value="100.00"' in page.text
    state = html.unescape(re.search(r'name="state" value=(["\'])(.*?)\1', page.text)[2])
    assert json.loads(state)["headers"][0]["opening_balance"] is None


@pytest.mark.parametrize("path", ["/accounting/reconcile/bank/b1/preview/j1",
                                  "/accounting/reconcile/bank/b1/preview/j1/import"])
@pytest.mark.parametrize("state", ["!!!not-json!!!", "[1, 2]", '{"headers": "x"}', '{"column_map": [1]}'])
async def test_a_preview_state_it_did_not_render_is_refused_and_nothing_is_sent(ui_client, path, state):
    preview, imp = AsyncMock(), AsyncMock()
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", preview), patch("ui.api_client.import_statement", imp):
        r = await ui_client.post(path, data={"state": state, "idempotency_key": "k1"})
    assert r.status_code == 400
    preview.assert_not_awaited()
    imp.assert_not_awaited()


_REPEAT = {"line_date": "2026-01-09", "description": "COFFEE", "amount": "-4.50", "reference": None,
           "raw_balance": None, "fitid": None, "source": "csv", "counterparty_account": None, "raw_csv_row": {"a": "1"},
           "flags": [], "fingerprint": "fp-r", "counterparty_key": "COFFEE:out", "duplicate": False,
           "probable": True, "repeats": "2025-12-31", "ticked": False}
_IN_BOOKS = {**_REPEAT, "description": "RENT", "amount": "-900.00", "fingerprint": "fp-b", "repeats": None}
_NEW = {**_REPEAT, "description": "LUNCH", "fingerprint": "fp-n", "probable": False, "ticked": True}
_POSSIBLE = {"job_id": "j1", "bank_id": "b1", "receipts": [], "failed_steps": [], "statements": [{
    "file_id": "f1", "header": {"opening_balance": "1000.00", "closing_balance": "91.00", "period_start": "2026-01-01",
                                "period_end": "2026-01-31", "currency": "USD"},
    "lines": [_REPEAT, _IN_BOOKS, _NEW], "tie": {"ok": True}, "blocking": [], "notices": []}]}


async def test_a_possible_repeat_shows_why_it_is_left_out_with_a_box_that_ticks_it_in(ui_client):
    """A line left out as a possible repeat says which statement it may repeat (or that it
    may already be in the books) and carries a box tied to the Import form; a new line has
    neither."""
    from ui.i18n import t
    with patch("ui.api_client.statement_preview", AsyncMock(return_value=_POSSIBLE)):
        html = (await _get(ui_client, "/accounting/reconcile/bank/b1/preview/j1", _TABLE)).text
    assert t("bank.preview_may_repeat", date="2025-12-31") in html
    assert t("bank.preview_in_books") in html
    form_id = _tag(html, r'<form[^>]+id="(statement-import-j1)"')
    boxes = re.findall(r'<input[^>]+name="tick"[^>]*>', html)
    assert [re.search(r'value="([^"]+)"', b).group(1) for b in boxes] == ["0:0", "0:1"]
    assert all('form="statement-import-j1"' in b and 'type="checkbox"' in b for b in boxes) and form_id


async def test_import_sends_the_lines_ticked_in_and_leaves_the_others_to_the_review(ui_client):
    """Import with a possible repeat ticked sends the statement's lines as read with that one
    ticked; the box left empty keeps the review's choice. Nothing ticked sends headers only."""
    preview, imp = AsyncMock(return_value=_POSSIBLE), AsyncMock(return_value={})
    _signed_in(ui_client)
    state = json.dumps({"headers": [_POSSIBLE["statements"][0]["header"]], "column_map": None})
    with patch("ui.api_client.statement_preview", preview), patch("ui.api_client.import_statement", imp):
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1/import",
                                 data={"state": state, "idempotency_key": "k1", "tick": "0:0"})
        assert r.status_code == 204, r.text
        sent = imp.await_args.args[1]["statements"][0]
        assert [l.get("ticked") for l in sent["lines"]] == [True, None, None]
        assert set(sent["lines"][0]) <= {"line_date", "description", "amount", "reference", "raw_balance", "fitid",
                                         "source", "counterparty_account", "raw_csv_row", "flags", "ticked"}
        assert sent["lines"][0]["description"] == "COFFEE" and sent["lines"][0]["raw_csv_row"] == {"a": "1"}
        imp.reset_mock()
        preview.reset_mock()
        await ui_client.post("/accounting/reconcile/bank/b1/preview/j1/import",
                             data={"state": state, "idempotency_key": "k2"})
        assert "lines" not in imp.await_args.args[1]["statements"][0]
        preview.assert_not_awaited()


async def test_a_header_figure_edit_with_an_unreadable_position_is_refused(ui_client):
    preview = AsyncMock()
    _signed_in(ui_client)
    with patch("ui.api_client.statement_preview", preview):
        r = await ui_client.post("/accounting/reconcile/bank/b1/preview/j1", data={
            "state": json.dumps({"headers": [{}], "column_map": None}), "field": "closing_balance",
            "idx": "first", "value": "10"})
    assert r.status_code == 400
    preview.assert_not_awaited()


async def test_a_bank_page_that_cannot_open_goes_to_the_bank_list_saying_why(ui_client):
    from ui.api_client import APIError
    _signed_in(ui_client)
    with patch("ui.api_client.get_bank_account", AsyncMock(side_effect=APIError(404, "Bank account not found"))):
        r = await ui_client.get("/accounting/reconcile/bank/b9")
    assert r.status_code == 302
    assert r.headers["location"] == "/accounting/reconcile/start?msg=" + quote("Bank account not found", safe="")
    page = await _get(ui_client, r.headers["location"], _TABLE)
    assert "Bank account not found" in page.text
    assert 'href="/settings/accounting?tab=bank-accounts"' in page.text


async def test_complete_reads_on_the_bank_page_what_completed_and_where_it_stopped(ui_client):
    from ui.i18n import t
    done = AsyncMock(return_value={"completed": [{"id": "s1"}], "stopped_at": {"reason": "Statement s2 does not tie"}})
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", done):
            r = await ui_client.post("/accounting/reconcile/bank/b1/complete", data={"idempotency_key": "k1"})
    finally:
        for p in patches:
            p.stop()
    assert r.status_code == 200, r.text
    assert done.await_args.args[1:] == ("b1", "complete", {"idempotency_key": "k1"})
    assert t("bank.completed", n=1) in r.text and "Statement s2 does not tie" in r.text
    assert 'id="bank-body"' in r.text


# ── Settings: rules on every bank ───────────────────────────────────────────

async def test_a_rule_can_be_added_for_every_bank(ui_client):
    """The rules tab offers Every bank first, names each rule's bank, and a rule saved with
    Every bank goes to the API with no bank, which the API keeps as a rule on every bank."""
    from ui.i18n import t
    every = {"id": "r1", "bank_account_id": None, "match_pattern": "FEE", "match_type": "contains",
             "target_account_code": "5100", "is_active": True, "times_applied": 0}
    one = {**every, "id": "r2", "bank_account_id": "b1", "match_pattern": "RENT"}
    create = AsyncMock(return_value=every)
    ui_client.cookies.update({"celerp_token": make_test_token(role="owner")})
    with patch("ui.api_client.create_recon_rule", create), \
         patch("ui.api_client.get_recon_rules", AsyncMock(return_value={"items": [every, one]})), \
         patch("ui.api_client.get_bank_accounts", AsyncMock(return_value={"items": [_BANK]})):
        r = await ui_client.post("/settings/accounting/rules", data={
            "bank_account_id": "", "match_pattern": "FEE", "match_type": "contains", "target_account_code": "5100"})
    assert r.status_code == 200 and "error-banner" not in r.text, r.text
    assert create.await_args.args[1]["bank_account_id"] is None
    select = re.search(r'<select[^>]*name="bank_account_id".*?</select>', r.text, re.S).group(0)
    first = re.search(r"<option[^>]*>([^<]*)</option>", select)
    assert first.group(1) == t("acct.rule_every_bank") and 'value=""' in first.group(0)
    rows = re.findall(r"<tr>.*?</tr>", r.text, re.S)
    assert any("FEE" in row and t("acct.rule_every_bank") in row for row in rows)
    assert any("RENT" in row and "Main Bank" in row for row in rows)


async def test_a_rule_without_a_pattern_or_account_is_refused_naming_both(ui_client):
    from ui.i18n import t
    create = AsyncMock()
    ui_client.cookies.update({"celerp_token": make_test_token(role="owner")})
    with patch("ui.api_client.create_recon_rule", create):
        r = await ui_client.post("/settings/accounting/rules", data={"bank_account_id": "", "match_pattern": "",
                                                                     "target_account_code": "5100"})
    assert t("acct.rule_pattern_and_account_code_are_required") in r.text and not create.await_count


async def _post_ticked(ui_client, data, answer):
    action = AsyncMock(return_value=answer)
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", action):
            r = await ui_client.post("/accounting/reconcile/bank/b1/post-ticked", data=data)
    finally:
        for p in patches:
            p.stop()
    return r, action


async def test_post_ticked_sends_each_line_with_the_suggestion_it_showed_and_says_which_were_matched(ui_client):
    from ui.i18n import t
    r, action = await _post_ticked(ui_client, {"group_key": ["SPARSE:WITHDRAWAL:out"], "line_id": ["l1", "l2"],
                                               "version": ["v1", "v2"], "idempotency_key": "k1"},
                                   {"results": [{"line_id": "l1", "ok": True},
                                                {"line_id": "l2", "ok": True, "matched_instead": True}]})
    assert r.status_code == 200, r.text
    assert action.await_args.args[1:] == ("b1", "resolve", {
        "accept": {"group_keys": ["SPARSE:WITHDRAWAL:out"], "line_ids": ["l1", "l2"],
                   "versions": {"l1": "v1", "l2": "v2"}}, "idempotency_key": "k1"})
    assert t("bank.posted_outcome", n=2) in r.text and t("bank.matched_instead", n=1) in r.text


@pytest.mark.parametrize("data", [{"group_key": ["g"]}, {"line_id": ["l1"], "version": ["v1"]}, {}])
async def test_post_ticked_with_nothing_ticked_sends_nothing_and_says_so(ui_client, data):
    from ui.i18n import t
    r, action = await _post_ticked(ui_client, {**data, "idempotency_key": "k1"}, {"results": []})
    assert r.status_code == 200, r.text
    assert not action.await_count and t("bank.nothing_ticked") in r.text


async def test_a_refused_line_answer_shows_its_reason_on_the_form(ui_client):
    from ui.i18n import refusal_text

    reason = catalog_refusal("acct.err_transfer_same_bank")
    answer = {"results": [{"line_id": "l1", "ok": False, "je_ids": [], "reason": reason, "matched_instead": False}]}
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", AsyncMock(return_value=answer)):
            r = await ui_client.post("/accounting/reconcile/bank/b1/resolve-line", data={
                "line_id": "l1", "form": "answer", "answer": "post:5100", "idempotency_key": "k1"})
    finally:
        for p in patches:
            p.stop()
    assert r.status_code == 200 and "form-error" in r.text, r.text[:400]
    assert refusal_text(reason).split("'")[-1] in r.text, r.text[:600]  # the text after the apostrophe HTML escapes


@pytest.mark.parametrize("state,recipients,kind", [
    ("sent", [("Ann", "sent")], "success"),
    ("not_sent", [], "warning"),
    ("failed", [("Ann", "failed"), ("Bo", "sent")], "warning"),
    ("unconfirmed", [("Ann", "unconfirmed")], "warning"),
])
async def test_an_ask_shows_as_a_success_only_when_its_email_reads_as_sent(ui_client, state, recipients, kind):
    """The page takes the Ask's own email state: a success only when it reads as sent, never
    because no recipient is still being sent to."""
    out = {"asked": ["l1"], "outcome": "Asked about 1 line.",
           "email": {"state": state, "recipients": [{"name": n, "state": s} for n, s in recipients]}}
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", AsyncMock(return_value=out)):
            r = await ui_client.post("/accounting/reconcile/bank/b1/ask", data={
                "line_id": "l1", "note": "", "idempotency_key": "k1"})
    finally:
        for p in patches:
            p.stop()
    assert re.findall(r"flash flash--(\w+)", r.text) == [kind], r.text[-900:]


async def test_an_ask_whose_answer_did_not_come_back_shows_its_stored_state_not_an_error(ui_client):
    """An Ask's email can take longer than the page waits for the API. When no answer comes
    back, the page reads the Ask again under the same key, which answers as stored: it shows
    that the email is still being sent, with Check again under that key, and then how it went."""
    import ui.api_client as api
    from ui.i18n import t

    def stored(state, words):
        return {"asked": ["l1"], "outcome": f"Asked about 1 line. {words}",
                "email": {"state": state, "recipients": [{"name": "Ann", "state": state}]}}
    pending, sent = stored("sending", "The email to Ann is still being sent."), stored("sent", "Ann got an email.")
    form = {"line_id": "l1", "note": "What was this?", "idempotency_key": "k1"}
    action = AsyncMock(side_effect=[api._no_response(504, api.timeout_message()), pending, sent])
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", action):
            first = await ui_client.post("/accounting/reconcile/bank/b1/ask", data=form)
            again = re.search(r"hx-vals='([^']*)'[^>]*>" + re.escape(t("btn.check_again")), first.text)
            assert again, first.text[-900:]
            assert json.loads(again.group(1).replace("&quot;", '"')) == form, again.group(1)
            second = await ui_client.post("/accounting/reconcile/bank/b1/ask", data=form)
    finally:
        for p in patches:
            p.stop()
    assert [c.args[1:] for c in action.await_args_list] == [("b1", "ask", {
        "line_ids": ["l1"], "note": "What was this?", "idempotency_key": "k1"})] * 3
    assert pending["outcome"] in first.text and "flash--error" not in first.text, first.text[-900:]
    assert api.timeout_message() not in first.text
    assert sent["outcome"] in second.text and t("btn.check_again") not in second.text, second.text[-900:]


async def test_a_stop_on_a_lookalike_entry_offers_match_it_and_post_anyway(ui_client):
    """A line stopped on an entry that only shares its money and date re-renders with the entry
    carried along: "Post anyway" sends it as separate_from, "Match it" matches it instead."""
    from ui.i18n import t

    reason = catalog_refusal("acct.recon_reason_looks_like", count=1, date="2026-01-09")
    stopped = {"results": [{"line_id": "l1", "ok": False, "je_ids": [], "reason": reason, "matched_instead": False,
                            "candidates": ["je:7"]}]}
    _signed_in(ui_client)
    patches = _api(_TABLE)
    for p in patches:
        p.start()
    try:
        with patch("ui.api_client.bank_action", AsyncMock(return_value=stopped)) as action:
            r = await ui_client.post("/accounting/reconcile/bank/b1/resolve-line", data={
                "line_id": "l1", "form": "answer", "answer": "post:5100", "idempotency_key": "k1"})
            assert t("bank.post_anyway") in r.text and t("bank.match_it") in r.text, r.text[:600]
            assert 'name="separate_from" value="je:7"' in r.text and 'name="match" value="je:7"' in r.text
            await ui_client.post("/accounting/reconcile/bank/b1/resolve-line", data={
                "line_id": "l1", "form": "answer", "answer": "post:5100", "separate_from": "je:7", "idempotency_key": "k2"})
            assert action.await_args.args[3]["decisions"][0]["separate_from"] == ["je:7"]
            await ui_client.post("/accounting/reconcile/bank/b1/resolve-line", data={
                "line_id": "l1", "form": "answer", "answer": "post:5100", "match": "je:7", "idempotency_key": "k3"})
            assert action.await_args.args[3]["decisions"][0] == {"line_ids": ["l1"], "kind": "match", "je_ids": ["je:7"]}
    finally:
        for p in patches:
            p.stop()


async def _ask_unanswered(ui_client, unanswered):
    """The bank page's Ask when the API's answer does not come back, then the stored Ask."""
    stored = {"asked": ["l1"], "outcome": "Asked about 1 line. The email to Ann is still being sent.",
              "email": {"state": "sending", "recipients": [{"name": "Ann", "state": "sending"}]}}
    patches = [*_api(_TABLE), patch("ui.api_client.bank_action", AsyncMock(side_effect=[unanswered, stored]))]
    for p in patches:
        p.start()
    try:
        r = await ui_client.post("/accounting/reconcile/bank/b1/ask",
                                 data={"line_id": "l1", "note": "", "idempotency_key": "k1"})
    finally:
        for p in patches:
            p.stop()
    return r.text, stored["outcome"]


async def _statements_unanswered(ui_client, unanswered):
    """The donors page's send when the API's answer does not come back, then the stored sends."""
    from ui.i18n import sentence

    stored = {"donors": [{"contact_id": "c1", "name": "Cy Donor", "sends": 1, "state": "sending"}]}
    with patch("ui.api_client.send_donor_statements", AsyncMock(side_effect=unanswered)), \
            patch("ui.api_client.donor_statements_preview", AsyncMock(return_value=stored)):
        r = await ui_client.post("/donors/statements/send",
                                 data={"from": "2026-03-01", "to": "2026-03-31", "confirm": "on"})
    return r.headers.get("HX-Trigger") or r.text, json.dumps(sentence("donors.done_sending", names="Cy Donor"))[1:-1]


# Each API module that sends email durably (email.send_durably): the UI call that reaches it,
# whether one call sends a batch (one email after another, so no wait covers it), and its page.
_DURABLE_SENDS = {
    "default_modules/celerp-accounting/celerp_accounting/statement_lines.py":
        ("bank_action", ("b1", "ask", {}), False, _ask_unanswered),
    "default_modules/celerp-accounting/celerp_accounting/donors.py":
        ("send_donor_statements", ("2026-03-01", "2026-03-31", True, {}), True, _statements_unanswered),
}


async def test_a_page_that_waits_less_than_its_emails_can_take_shows_the_stored_send(ui_client, monkeypatch):
    """An email may be with the mail server for email.SEND_TIMEOUT, and a batch for that long per
    email. A page whose API call waits less than its send can take must, when no answer comes
    back, show the send as stored and never the timeout or a failure; every durable sender is
    listed here with the UI call that reaches it."""
    from contextlib import asynccontextmanager

    import httpx

    import ui.api_client as api
    from celerp.services import email
    from shipped_sources import APP_ROOTS, REPO

    senders = {str(p.relative_to(REPO)) for top in APP_ROOTS for p in (REPO / top).rglob("*.py")
               if "tests" not in p.parts and "send_durably(" in p.read_text(encoding="utf-8")}
    assert senders - {"celerp/services/email.py"} == set(_DURABLE_SENDS), "list each durable sender with its UI call"
    waits: list[float] = []

    @asynccontextmanager
    async def recorded(token, timeout=10.0):
        waits.append(timeout)
        answer = httpx.Response(200, json={}, request=httpx.Request("POST", "http://api"))
        yield AsyncMock(post=AsyncMock(return_value=answer))

    _signed_in(ui_client)
    unanswered = api._no_response(504, api.timeout_message())
    for call, args, batch, page in _DURABLE_SENDS.values():
        with monkeypatch.context() as m:
            m.setattr(api, "_api_client", recorded)
            await getattr(api, call)("token", *args)
        if not batch and waits[-1] >= email.SEND_TIMEOUT.total_seconds():
            continue  # the page waits as long as the one email can take
        shown, stored = await page(ui_client, unanswered)
        assert stored in shown, (call, shown[-600:])
        assert api.timeout_message() not in shown and "error" not in shown, (call, shown[-600:])
    assert len(waits) == len(_DURABLE_SENDS)


async def test_a_bank_list_whose_session_ended_goes_to_sign_in(ui_client):
    from ui.api_client import APIError
    _signed_in(ui_client)
    with patch("ui.api_client.get_bank_accounts", AsyncMock(side_effect=APIError(401, "Session expired"))):
        r = await ui_client.get("/accounting/reconcile/start")
    assert r.status_code == 302 and r.headers["location"] == "/login"


async def test_a_refusal_in_any_script_reaches_the_bank_list_whole(ui_client):
    """The reason travels in the address: letters outside ASCII and the characters an
    address reads as its own (&, #, +) arrive as written."""
    from ui.api_client import APIError
    reason = "Konto für Söhne & Töchter #1 + 2 ไม่พบ"
    _signed_in(ui_client)
    with patch("ui.api_client.get_bank_account", AsyncMock(side_effect=APIError(404, reason))):
        r = await ui_client.get("/accounting/reconcile/bank/b9")
    assert r.headers["location"] == "/accounting/reconcile/start?msg=" + quote(reason, safe="")
    page = await _get(ui_client, r.headers["location"], _TABLE)
    assert reason.replace("&", "&amp;") in page.text


async def test_post_ticked_names_matched_entries_only_when_there_are_some(ui_client):
    from ui.i18n import t
    r, _ = await _post_ticked(ui_client, {"group_key": ["SPARSE:WITHDRAWAL:out"], "line_id": ["l1"], "version": ["v1"],
                                          "idempotency_key": "k1"}, {"results": [{"line_id": "l1", "ok": True}]})
    assert r.status_code == 200, r.text
    assert t("bank.posted_outcome", n=1) in r.text and t("bank.matched_instead", n=0) not in r.text


async def test_the_bank_page_reads_the_view_and_search_it_was_asked_for_and_leads_back(ui_client):
    """A view the page does not have opens the lines still to do; the search reaches
    the read; Back goes to the bank list."""
    from ui.i18n import t
    patches = _api(_TABLE)
    mocks = [p.start() for p in patches]
    try:
        _signed_in(ui_client)
        r = await ui_client.get("/accounting/reconcile/bank/b1", params={"view": "everything", "q": " rent "})
    finally:
        for p in patches:
            p.stop()
    assert r.status_code == 200, r.text
    assert mocks[2].await_args.kwargs == {"view": "open", "q": "rent"}
    assert re.search(rf'<a [^>]*href="/accounting/reconcile/start"[^>]*>{re.escape(t("btn.back"))}<', r.text)
