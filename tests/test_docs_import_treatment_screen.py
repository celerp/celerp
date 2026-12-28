# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The document import screen asks, per document that posts, how it enters the books.

Initial conditions: the review step of /docs/import with a spreadsheet of issued bills, an
issued invoice and a draft quotation. Each document that posts (a bill, invoice or credit
note) gets a choice on the confirm panel, newest first: Already in my opening balances,
Record it now, or ``--`` (no choice). The company's opening balance date pre-fills it: a
document dated on or before that date is offered as already in the opening balances, a
later one as recorded now. With no date, a bill is left at ``--`` (the import refuses it
until it is chosen) and an invoice or credit note is recorded now, as the import does when
it is not told. The chosen treatment travels with the document to the import.
"""
from __future__ import annotations

import re
import uuid
from unittest.mock import AsyncMock

import pytest
from fasthtml.common import to_xml

import ui.api_client as api_client
from test_import_upsert import _Routes, _numbered_via, _staged_form

pytestmark = pytest.mark.asyncio

_CSV = (
    "doc_type,doc_number,date,status,total\n"
    "bill,B-OLD,2026-01-15,awaiting_payment,100\n"
    "bill,B-NEW,2026-02-10,awaiting_payment,100\n"
    "invoice,I-1,2026-02-01,sent,50\n"
    "quotation,Q-1,2026-02-20,draft,10\n"
)


def _screen(monkeypatch, company: dict):
    from ui.routes import docs_import

    monkeypatch.setattr(docs_import, "_token", lambda request: "tok")

    monkeypatch.setattr("ui.config.get_token", lambda request: "tok")
    monkeypatch.setattr(api_client, "get_company", AsyncMock(return_value=company))
    routes = _Routes()
    docs_import.setup_routes(routes)
    return routes.post_routes


def _choice(html: str, doc_type: str, number: str) -> str | None:
    """The selected value of a document's treatment select, or None with no select."""
    m = re.search(rf'<select[^>]*name="treatment:{doc_type}:{number}"[^>]*>(.*?)</select>', html, re.S)
    if m is None:
        return None
    sel = re.search(r'<option value="([^"]*)" selected', m.group(1))
    return sel.group(1) if sel else ""


async def _review(monkeypatch, company) -> str:
    routes = _screen(monkeypatch, {"id": str(uuid.uuid4()), **company})
    form = await _staged_form("tok", _CSV)
    return to_xml(await routes["/docs/import/revalidate"](form))


async def test_the_opening_balance_date_prefills_each_document_newest_first(monkeypatch):
    html = await _review(monkeypatch, {"opening_balance_date": "2026-01-31"})
    assert _choice(html, "bill", "B-OLD") == "opening_balances"
    assert _choice(html, "bill", "B-NEW") == "record_now"
    assert _choice(html, "invoice", "I-1") == "record_now"
    assert _choice(html, "quotation", "Q-1") is None
    assert "fund_all" not in html  # funds are off: no fund controls
    assert html.index("treatment:bill:B-NEW") < html.index("treatment:invoice:I-1") < html.index(
        "treatment:bill:B-OLD")
    assert "2026-01-31" in html
    # The choice is inside the form the import button submits.
    form = re.search(r"<form.*?</form>", html, re.S).group(0)
    assert "treatment:bill:B-OLD" in form


async def test_with_no_opening_balance_date_a_bill_waits_for_a_choice(monkeypatch):
    html = await _review(monkeypatch, {"opening_balance_date": None})
    assert _choice(html, "bill", "B-OLD") == ""
    assert _choice(html, "bill", "B-NEW") == ""
    assert _choice(html, "invoice", "I-1") == "record_now"
    m = re.search(r'name="treatment:bill:B-OLD"[^>]*>(.*?)</select>', html, re.S)
    assert '<option value="" selected>--</option>' in m.group(1)


async def test_the_chosen_treatment_travels_with_the_document(client, session, auth, monkeypatch):
    from ui.routes import docs_import

    async def _batch(_tok, path, records, upsert=False, fund_choices=None):
        return (await client.post(path, headers=auth["headers"], json={"records": records,
                                                                       "upsert": upsert})).json()

    routes = _screen(monkeypatch, {"id": str(auth["company_id"])})
    monkeypatch.setattr(docs_import.api, "batch_import", _batch)
    monkeypatch.setattr(docs_import.api, "numbered_ids", _numbered_via(client, auth["headers"]))
    confirm = routes["/docs/import/confirm"]
    csv_text = "doc_type,doc_number,date,status,total\nbill,TB-1,2026-01-15,awaiting_payment,100\n"

    left = to_xml(await confirm(await _staged_form("tok", csv_text, **{"treatment:bill:TB-1": ""})))
    assert "Already in my opening balances" in left, left

    chosen = await _staged_form("tok", csv_text, **{"treatment:bill:TB-1": "opening_balances"})
    to_xml(await confirm(chosen))
    rows = (await client.get("/docs", headers=auth["headers"], params={"q": "TB-1"})).json()["items"]
    assert len(rows) == 1, rows
    doc = (await client.get(f"/docs/{rows[0]['id']}", headers=auth["headers"])).json()
    assert doc.get("import_treatment") == "opening_balances", doc


@pytest.mark.parametrize("treatment, linked", [("opening_balances", True), ("record_now", False)])
async def test_docs_import_result_links_tie_out_for_opening_documents(client, auth, monkeypatch, treatment, linked):
    """After importing documents the opening balances hold, the result offers the check
    of those balances against them; a file recorded now has nothing to check."""
    from ui.routes import docs_import

    async def _batch(_tok, path, records, upsert=False, fund_choices=None):
        return (await client.post(path, headers=auth["headers"], json={"records": records,
                                                                       "upsert": upsert})).json()

    routes = _screen(monkeypatch, {"id": str(auth["company_id"])})
    monkeypatch.setattr(docs_import.api, "batch_import", _batch)
    monkeypatch.setattr(docs_import.api, "numbered_ids", _numbered_via(client, auth["headers"]))
    number = f"TL-{uuid.uuid4().hex[:6]}"
    csv_text = f"doc_type,doc_number,date,status,total\ninvoice,{number},2026-01-15,sent,100\n"
    form = await _staged_form("tok", csv_text, **{f"treatment:invoice:{number}": treatment})
    html = to_xml(await routes["/docs/import/confirm"](form))
    assert ('href="/reports/opening-tie-out"' in html) is linked, html


async def test_revalidating_keeps_the_treatment_the_user_chose(monkeypatch):
    """B-OLD is switched to Record it now and B-NEW left at --, a cell fixed and the file
    revalidated: both choices survive the re-render instead of going back to the prefill."""
    routes = _screen(monkeypatch, {"id": str(uuid.uuid4()), "opening_balance_date": "2026-01-31"})
    form = await _staged_form("tok", _CSV, **{"treatment:bill:B-OLD": "record_now",
                                              "treatment:bill:B-NEW": ""})
    html = to_xml(await routes["/docs/import/revalidate"](form))
    assert _choice(html, "bill", "B-OLD") == "record_now"
    assert _choice(html, "bill", "B-NEW") == ""
    assert _choice(html, "invoice", "I-1") == "record_now"


async def test_a_date_that_cannot_be_read_leaves_every_document_to_be_chosen(monkeypatch):
    """Opening date 2026-01-31 and documents dated 15/01/2026, a form the import does not
    read as a date: neither the invoice nor the bill is filled in, so a document already in
    the opening receivables or payables is never booked again by default."""
    csv_text = ("doc_type,doc_number,date,status,total\n"
                "invoice,I-OLD,15/01/2026,sent,50\n"
                "credit_note,C-OLD,15/01/2026,sent,5\n"
                "bill,B-OLD,15/01/2026,awaiting_payment,100\n"
                "invoice,I-NEW,2026-02-15,sent,50\n")
    routes = _screen(monkeypatch, {"id": str(uuid.uuid4()), "opening_balance_date": "2026-01-31"})
    html = to_xml(await routes["/docs/import/revalidate"](await _staged_form("tok", csv_text)))
    assert _choice(html, "invoice", "I-OLD") == ""
    assert _choice(html, "credit_note", "C-OLD") == ""
    assert _choice(html, "bill", "B-OLD") == ""
    assert _choice(html, "invoice", "I-NEW") == "record_now"


async def test_an_imported_document_keeps_its_date_and_posts_on_it(client, session, auth, monkeypatch):
    """The file's date column is the document's Issue date: an invoice recorded now is dated
    it and its entry posts on it, and one dated inside a locked period is refused naming the
    lock date instead of posting undated."""
    from sqlalchemy import select

    from celerp.models.projections import Projection
    from ui.routes import docs_import

    async def _batch(_tok, path, records, upsert=False, fund_choices=None):
        return (await client.post(path, headers=auth["headers"], json={"records": records,
                                                                       "upsert": upsert})).json()

    routes = _screen(monkeypatch, {"id": str(auth["company_id"])})
    monkeypatch.setattr(docs_import.api, "batch_import", _batch)
    monkeypatch.setattr(docs_import.api, "numbered_ids", _numbered_via(client, auth["headers"]))

    async def _import(number: str, day: str) -> str:
        csv_text = f"doc_type,doc_number,date,status,total\ninvoice,{number},{day},sent,100\n"
        form = await _staged_form("tok", csv_text, **{f"treatment:invoice:{number}": "record_now"})
        return to_xml(await routes["/docs/import/confirm"](form))

    number = f"TD-{uuid.uuid4().hex[:6]}"
    await _import(number, "2026-02-03")
    rows = (await client.get("/docs", headers=auth["headers"], params={"q": number})).json()["items"]
    assert len(rows) == 1, rows
    doc = (await client.get(f"/docs/{rows[0]['id']}", headers=auth["headers"])).json()
    assert doc.get("issue_date") == "2026-02-03", doc
    entries = (await session.execute(select(Projection.state).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "journal_entry"))).scalars().all()
    issued = [e for e in entries if e.get("record_id") == doc["id"]]
    assert issued and all(str(e.get("ts") or "")[:10] == "2026-02-03" for e in issued), issued

    lock = await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": "2026-01-31"})
    assert lock.status_code == 200, lock.text
    try:
        locked = f"TD-{uuid.uuid4().hex[:6]}"
        html = await _import(locked, "2026-01-20")
        assert "locked up to 31 Jan 2026" in html, html
        assert not (await client.get("/docs", headers=auth["headers"], params={"q": locked})).json()["items"]
    finally:
        await client.post("/accounting/period-lock", headers=auth["headers"], json={"lock_date": None})


def _sent(html: str) -> dict[str, str]:
    """What the browser sends for the choices of the review as they stand."""
    form = re.search(r"<form.*?</form>", html, re.S).group(0)
    sent = {name: (re.search(r'<option value="([^"]*)" selected', options) or [None, ""])[1]
            for name, options in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S)}
    hidden = {re.search(r'name="([^"]+)"', tag)[1]: re.search(r'value="([^"]*)"', tag)[1]
              for tag in re.findall(r'<input[^>]*type="hidden"[^>]*>', form)}
    return {**hidden, **sent}


async def test_a_file_of_more_documents_than_a_form_carries_is_imported_with_the_choices_made(monkeypatch):
    """1,300 documents that post are more than the 1,000 fields a request may hold. The newest
    are asked one by one and the others by group, so the import can be sent, and each document is
    imported with the choice of its own row or of its group."""
    from ui.routes import docs_import

    company = {"id": str(uuid.uuid4()), "opening_balance_date": "2026-01-31"}
    routes = _screen(monkeypatch, company)
    csv_text = "doc_type,doc_number,date,status,total\n" + "".join(
        [f"invoice,N-{i},2026-02-{i % 28 + 1:02d},sent,50\n" for i in range(600)]
        + [f"invoice,O-{i},2026-01-{i % 28 + 1:02d},sent,50\n" for i in range(600)]
        + [f"bill,B-{i},2026-01-05,awaiting_payment,50\n" for i in range(100)])
    html = to_xml(await routes["/docs/import/revalidate"](await _staged_form("tok", csv_text)))
    sent = _sent(html)
    assert len(sent) < 200, len(sent)
    groups = {name: value for name, value in sent.items() if name.startswith("treatment_rest:")}
    assert sorted(groups.values()) == ["opening_balances", "opening_balances", "record_now"], groups
    assert "500" in html and "600" in html  # how many documents each group holds

    imported: list[dict] = []

    async def _import(_tok, _resource, records, *_a, **_k):
        imported.extend(r["data"] for r in records)
        return {"created": len(records), "skipped": 0, "errors": []}

    monkeypatch.setattr(docs_import, "import_numbered", _import)
    bills = next(name for name in groups if ":bill:" in name)
    one = next(name for name in sent if name.startswith("treatment:invoice:N-"))
    # The opening balance date is changed before Import is pressed: the choices made still hold.
    company["opening_balance_date"] = "2026-03-31"
    sent = {**sent, bills: "record_now", one: "opening_balances"}
    await routes["/docs/import/confirm"](await _staged_form("tok", csv_text, **{
        k: v for k, v in sent.items() if k != "csv_ref"}))
    chosen = {d["doc_number"]: d.get("import_treatment") for d in imported}
    assert len(chosen) == 1300
    assert {v for n, v in chosen.items() if n.startswith("B-")} == {"record_now"}
    assert {v for n, v in chosen.items() if n.startswith("O-")} == {"opening_balances"}
    number = one.rsplit(":", 1)[1]
    assert chosen.pop(number) == "opening_balances"
    assert {v for n, v in chosen.items() if n.startswith("N-")} == {"record_now"}
    # Shown again, the review keeps the choice of a group.
    company["opening_balance_date"] = "2026-01-31"
    again = _sent(to_xml(await routes["/docs/import/revalidate"](await _staged_form("tok", csv_text, **{
        k: v for k, v in sent.items() if k != "csv_ref"}))))
    assert again[bills] == "record_now"


async def test_with_funds_on_the_review_lists_the_first_lines_and_says_what_the_others_take(monkeypatch):
    """1,300 document lines with funds on: 100 are listed with a fund of their own, and the
    review says that the other 1,200 take the fund chosen for all documents."""
    routes = _screen(monkeypatch, {"id": str(uuid.uuid4()), "settings": {"funds_enabled": True}})
    monkeypatch.setattr(api_client, "list_funds", AsyncMock(return_value={"items": []}))
    csv_text = "doc_type,doc_number,date,status,total,line_sku,line_qty,line_total_price\n" + "".join(
        f"invoice,F-{i},2026-02-01,draft,50,S,1,50\n" for i in range(1300))
    html = to_xml(await routes["/docs/import/revalidate"](await _staged_form("tok", csv_text)))
    assert len(set(re.findall(r'name="(fund_line:[^"]+)"', html))) == 100
    assert 'name="fund_all"' in html and "The other 1,200 take the fund" in html
