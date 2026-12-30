# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-010: a document's Related records, read from the links the records store.

Direct parent and children only, both ways: a quotation converted to an invoice, a consignment
out invoiced, a credit note against its invoice, a delivery note shipping invoices. Proforma and
PO references are text. Every query keeps to the company, and a record the reader may not see,
or that the company does not hold, is left out entirely.
"""
from __future__ import annotations

import datetime as _dt
import uuid

import pytest
from fasthtml.common import to_xml

from celerp.models.projections import Projection
from test_helpers import invite_user, register_admin


def _company_id(token: str) -> str:
    from celerp.services.auth import get_token_claims
    return get_token_claims(token)["company_id"]


def _seed(session, company_id, entity_type: str, entity_id: str, state: dict) -> None:
    session.add(Projection(company_id=company_id, entity_id=entity_id, entity_type=entity_type,
                           state=state, version=1, updated_at=_dt.datetime.now(_dt.timezone.utc)))


async def _related(client, h, entity_id: str) -> dict:
    base = "/lists" if entity_id.startswith("list:") else "/docs"
    r = await client.get(f"{base}/{entity_id}/related", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(rows: list[dict]) -> list:
    return [r["id"] for r in rows]


@pytest.mark.asyncio
async def test_parents_and_children_both_ways(client, session):
    tok = await register_admin(client)
    h, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    q, memo, inv, cn, ship = f"list:Q{tag}", f"doc:M{tag}", f"doc:I{tag}", f"doc:C{tag}", f"list:S{tag}"
    _seed(session, cid, "list", q, {"list_type": "quotation", "ref_id": f"QUO-{tag}", "converted_to": inv,
                                    "status": "converted", "total": 100, "currency": "USD"})
    _seed(session, cid, "doc", memo, {"doc_type": "memo", "ref_id": f"MEM-{tag}", "converted_to": inv, "status": "converted"})
    _seed(session, cid, "doc", inv, {"doc_type": "invoice", "doc_number": f"INV-{tag}", "source_list_id": q,
                                     "source_memo_id": memo, "status": "awaiting_payment", "total": 100,
                                     "issue_date": "2026-10-28", "currency": "USD",
                                     "source_proforma_ref": f"PF-{tag}", "source_po_ref": f"PO-{tag}"})
    _seed(session, cid, "doc", cn, {"doc_type": "credit_note", "doc_number": f"CN-{tag}", "original_doc_id": inv,
                                    "status": "final", "total": 10})
    _seed(session, cid, "list", ship, {"list_type": "shipping_doc", "ref_id": f"SHP-{tag}", "source_docs": [inv]})
    await session.flush()

    got = await _related(client, h, inv)
    assert set(_ids(got["created_from"])) == {q, memo, None}
    texts = {(r["type"], r["number"]) for r in got["created_from"] if r["id"] is None}
    assert texts == {("proforma", f"PF-{tag}"), ("purchase_order", f"PO-{tag}")}
    assert all(not r["linked"] for r in got["created_from"] if r["id"] is None)
    assert set(_ids(got["created_to"])) == {cn, ship}
    invoice_row = next(r for r in (await _related(client, h, cn))["created_from"])
    assert (invoice_row["id"], invoice_row["number"], invoice_row["date"], invoice_row["total"]) == (inv, f"INV-{tag}", "2026-10-28", 100)

    assert _ids((await _related(client, h, q))["created_to"]) == [inv]
    assert _ids((await _related(client, h, memo))["created_to"]) == [inv]
    assert _ids((await _related(client, h, ship))["created_from"]) == [inv]
    # Direct only: the quotation does not see the invoice's credit note.
    assert cn not in _ids((await _related(client, h, q))["created_to"])


@pytest.mark.asyncio
async def test_another_companys_records_never_show(client, session):
    from celerp.models.company import Company
    tok = await register_admin(client)
    h, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    other = uuid.uuid4()
    session.add(Company(id=other, name="Other Co", slug=f"other-{other.hex[:8]}"))
    await session.flush()
    inv = f"doc:I{tag}"
    _seed(session, cid, "doc", inv, {"doc_type": "invoice", "doc_number": f"INV-{tag}"})
    # Another company's note naming the same id, and a delivery note shipping it.
    _seed(session, str(other), "doc", f"doc:C{tag}", {"doc_type": "credit_note", "original_doc_id": inv})
    _seed(session, str(other), "list", f"list:S{tag}", {"list_type": "shipping_doc", "source_docs": [inv]})
    await session.flush()

    assert await _related(client, h, inv) == {"created_from": [], "created_to": []}
    r = await client.get(f"/docs/doc:C{tag}/related", headers=h)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_a_link_to_a_missing_record_is_left_out(client, session):
    tok = await register_admin(client)
    h, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    _seed(session, cid, "doc", f"doc:C{tag}", {"doc_type": "credit_note", "original_doc_id": f"doc:GONE{tag}"})
    await session.flush()

    got = await _related(client, h, f"doc:C{tag}")
    assert got == {"created_from": [], "created_to": []}
    assert f"GONE{tag}" not in str(got)


@pytest.mark.asyncio
async def test_a_link_to_another_companys_id_is_left_out(client, session):
    from celerp.models.company import Company
    tok = await register_admin(client)
    h, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    other = uuid.uuid4()
    session.add(Company(id=other, name="Other Co", slug=f"other-{other.hex[:8]}"))
    await session.flush()
    _seed(session, str(other), "doc", f"doc:I{tag}", {"doc_type": "invoice", "doc_number": f"SECRET-{tag}", "total": 999})
    _seed(session, cid, "doc", f"doc:C{tag}", {"doc_type": "credit_note", "original_doc_id": f"doc:I{tag}"})
    await session.flush()

    got = await _related(client, h, f"doc:C{tag}")
    assert got["created_from"] == [] and "SECRET" not in str(got) and "999" not in str(got)


@pytest.mark.asyncio
async def test_many_children_all_show(client, session):
    tok = await register_admin(client)
    h, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    inv = f"doc:I{tag}"
    _seed(session, cid, "doc", inv, {"doc_type": "invoice", "doc_number": f"INV-{tag}"})
    notes = [f"doc:C{tag}{i}" for i in range(3)]
    for n in notes:
        _seed(session, cid, "doc", n, {"doc_type": "credit_note", "original_doc_id": inv})
    await session.flush()
    assert sorted(_ids((await _related(client, h, inv))["created_to"])) == sorted(notes)


@pytest.mark.asyncio
async def test_a_role_without_view_documents_reads_nothing(client, session):
    tok = await register_admin(client)
    admin, cid, tag = {"Authorization": f"Bearer {tok}"}, _company_id(tok), uuid.uuid4().hex[:6].upper()
    _seed(session, cid, "doc", f"doc:I{tag}", {"doc_type": "invoice", "doc_number": f"INV-{tag}"})
    _seed(session, cid, "doc", f"doc:C{tag}", {"doc_type": "credit_note", "doc_number": f"CN-{tag}",
                                               "original_doc_id": f"doc:I{tag}"})
    await session.flush()
    await client.patch("/companies/me/role-permissions",
                       json={"perm_key": "view_documents", "role_key": "viewer", "granted": False}, headers=admin)
    viewer = {"Authorization": f"Bearer {await invite_user(client, session, admin, f'v{tag}@rel.test', 'viewer')}"}
    r = await client.get(f"/docs/doc:I{tag}/related", headers=viewer)
    assert r.status_code == 403 and f"CN-{tag}" not in r.text


# ── The card ─────────────────────────────────────────────────────────────

def test_the_card_links_records_and_shows_references_as_text():
    from ui.routes.documents import _doc_related_section
    data = {"created_from": [
        {"id": "list:Q1", "entity_type": "list", "type": "quotation", "number": "QUO-1", "date": "2026-10-01",
         "status": "converted", "total": 100, "currency": "USD", "linked": True},
        {"id": None, "entity_type": None, "type": "proforma", "number": "PF-9", "date": None, "status": None,
         "total": None, "currency": None, "linked": False}],
        "created_to": [{"id": "doc:C1", "entity_type": "doc", "type": "credit_note", "number": "CN-1",
                        "date": "2026-10-02", "status": "final", "total": 10, "currency": "USD", "linked": True}]}

    html = to_xml(_doc_related_section(data, "doc:I1"))
    assert 'href="/lists/list:Q1"' in html and 'href="/docs/doc:C1"' in html
    assert ">PF-9<" in html and 'href="/docs/None"' not in html
    # One table, the source first: how each record relates reads in its Type cell (GEN-010).
    assert "Source sales quotation" in html and "Source proforma" in html and "Created credit memo" in html
    assert html.index("Source sales quotation") < html.index("Created credit memo")
    assert 'class="status-chip' in html and html.count("<table") == 1
    for head in ("Document", "Type", "Date", "Status", "Amount"):
        assert f">{head}</th>" in html or f">{head}<" in html


def test_the_card_says_when_nothing_is_related():
    from ui.routes.documents import _doc_related_section
    html = to_xml(_doc_related_section({"created_from": [], "created_to": []}, "doc:I1"))
    assert "No records were created from this one" in html


@pytest.mark.asyncio
async def test_no_card_when_the_related_read_fails(monkeypatch):
    """A role refused, a record gone, or the documents module off: the card is an empty slot."""
    from httpx import ASGITransport, AsyncClient
    from unittest.mock import AsyncMock
    from test_helpers import make_test_token
    from ui.api_client import APIError
    from ui.app import app as ui_app

    for status in (403, 404):
        monkeypatch.setattr("ui.api_client.get_related_records", AsyncMock(side_effect=APIError(status, "no")))
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
            c.cookies.update({"celerp_token": make_test_token()})
            r = await c.get("/docs/doc:I1/related")
        assert r.status_code == 200 and "<table" not in r.text and "Related records" not in r.text
