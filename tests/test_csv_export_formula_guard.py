"""Every CSV export passes its cells through celerp/services/csv_export.py csv_safe, so a contact
name or line description starting with "=" is written as text, never run as a formula when the file
is opened in a spreadsheet: API GET /crm/contacts/export/csv and UI GET /docs/{id}/items/csv."""
import csv, io, os, sys
from unittest.mock import AsyncMock, patch

import pytest, pytest_asyncio
from httpx import ASGITransport, AsyncClient
from test_helpers import make_test_token
from test_contact_detail_writers import _reg

pytestmark = pytest.mark.asyncio
EVIL = '=HYPERLINK("http://evil.example/x","open")'


@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        yield c


async def test_contacts_export_neutralizes_formula_cells(client):
    h = await _reg(client)
    r = await client.post("/crm/contacts", headers=h, json={"name": EVIL})
    assert r.status_code == 200, r.text
    out = await client.get("/crm/contacts/export/csv", headers=h)
    assert out.status_code == 200, out.text
    names = [row["name"] for row in csv.DictReader(io.StringIO(out.text))]
    assert EVIL not in names, f"formula written raw into contacts export: {names}"
    assert "'" + EVIL in names


async def test_doc_line_items_csv_neutralizes_formula_cells(ui_client):
    doc = {"entity_id": "doc:x", "ref_id": "INV-1", "line_items": [{"sku": "S1", "description": EVIL,
                                                                   "quantity": 1, "unit_price": 5}]}
    ui_client.cookies.update({"celerp_token": make_test_token(role="owner")})
    with patch("ui.api_client.get_doc", new=AsyncMock(return_value=doc)):
        r = await ui_client.get("/docs/doc:x/items/csv")
    assert r.status_code == 200, r.text[:300]
    cells = [c for row in csv.reader(io.StringIO(r.text)) for c in row]
    assert EVIL not in cells, "formula written raw into document line-item CSV"


async def test_a_protected_cell_reads_back_as_the_stored_value(client):
    """Export then import is identity for a file marked as a Celerp export: the import reader
    removes the quote csv_safe added, so a phone "+66..." or a name "=1+1" comes back as typed."""
    from ui.routes.csv_import import read_tabular_source
    h = await _reg(client)
    stored = {"name": "=1+1", "phone": "+66 81 234 5678", "email": "'quoted@example.com"}
    r = await client.post("/crm/contacts", headers=h, json=stored)
    assert r.status_code == 200, r.text
    out = await client.get("/crm/contacts/export/csv", headers=h)
    assert out.status_code == 200, out.text
    rows, _header, err = read_tabular_source(out.content, "contacts.csv", celerp_export=True)
    assert err is None, err
    row = next(r for r in rows if r["phone"].endswith("5678"))
    assert {k: row[k] for k in stored} == stored



async def test_every_stored_value_reads_back_as_it_was_stored():
    """Export then import is identity for every value, including one that itself starts
    with a quote before a formula character ("'=x", "'+66"), and no exported cell starts
    with a formula character."""
    from celerp.services.csv_export import _FORMULA_START, csv_safe, csv_unquote_rows
    shapes = ["{t}x", "'{t}x", "''{t}x", "'''{t}", "x{t}", "{t}", "''x{t}"]
    values = {s.format(t=t) for s in shapes for t in _FORMULA_START} | {"", "'", "''", "'x", "x'", "plain"}
    broken = [(v, csv_safe(v)) for v in sorted(values)
              if csv_unquote_rows([{"v": csv_safe(v)}]) != [{"v": v}] or csv_safe(v)[:1] in _FORMULA_START]
    assert broken == []
