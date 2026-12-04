"""A file from outside Celerp imports exactly as written: a cell "'=ABC", "'+66" or "'-123"
keeps its leading quote, in a CSV and in a workbook, on every import path. Only a CSV the
user marks as a Celerp export has the quote the export adds against formulas taken off, so
export then import still gives back the stored value."""
from __future__ import annotations

import csv
import io
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from starlette.datastructures import FormData, UploadFile

from celerp.services.csv_export import CELERP_EXPORT_FIELD
from test_helpers import company_auth, make_test_token
from test_import_invariants import _company, stage_dir  # noqa: F401
from test_import_item_fields_invariants import _import

EXTERNAL = {"name": "'=ABC", "phone": "'+66 81 234 5678", "code": "'-123"}


def _csv(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode()


def _xlsx(rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(list(rows[0]))
    for row in rows:
        ws.append(list(row.values()))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@pytest.mark.parametrize("filename, build", [("people.csv", _csv), ("people.xlsx", _xlsx)])
def test_an_external_file_reads_exactly_as_written(filename, build):
    from ui.routes.csv_import import read_tabular_source
    rows, _header, err = read_tabular_source(build([EXTERNAL]), filename)
    assert err is None, err
    assert rows == [EXTERNAL]


def test_a_workbook_is_never_read_as_a_celerp_export():
    """Celerp exports CSV only, so a workbook marked as an export still reads exactly."""
    from ui.routes.csv_import import read_tabular_source
    rows, _header, err = read_tabular_source(_xlsx([EXTERNAL]), "people.xlsx", celerp_export=True)
    assert err is None, err
    assert rows == [EXTERNAL]


def _form(content: bytes, filename: str, **fields) -> FormData:
    return FormData([("csv_file", UploadFile(io.BytesIO(content), filename=filename)), *fields.items()])


@pytest.mark.parametrize("marked, expected", [
    (False, EXTERNAL), (True, {"name": "=ABC", "phone": "+66 81 234 5678", "code": "-123"})])
async def test_the_upload_form_reverses_the_export_quote_only_when_marked(stage_dir, marked, expected):  # noqa: F811
    """Every browser import stages its file through stage_tabular_upload: the quote comes off
    only when the user ticks that the file is a Celerp export, including after choosing the
    header row of a staged file."""
    from ui.routes import csv_import as ci
    token = make_test_token(role="owner")
    content = _csv([EXTERNAL])
    mark = {CELERP_EXPORT_FIELD: "on"} if marked else {}
    with patch("ui.api_client.get_company", new=AsyncMock(return_value=_company({}))):
        rows, _ref, err = await ci.stage_tabular_upload(token, _form(content, "people.csv", **mark))
        assert err is None, err
        assert rows == [expected]
        # The mark rides along when the file waits for a header row choice.
        lines = b"note line\n\n" + content
        _rows, _ref, asked = await ci.stage_tabular_upload(token, _form(lines, "people.csv", **mark))
        assert isinstance(asked, ci.UploadError) and asked.asks, asked
        page = str(ci._source_choice_form(asked, "/x"))
        assert (f'name="{CELERP_EXPORT_FIELD}"' in page) is marked
        source = FormData([("source_ref", asked.source_ref), ("header_row", "2"), *mark.items()])
        rows, _ref, err = await ci.stage_tabular_upload(token, source)
        assert err is None, err
        assert rows == [expected]


def test_the_upload_form_offers_the_celerp_export_choice():
    from ui.routes.csv_import import upload_form
    page = str(upload_form(template_href="/t", preview_action="/p"))
    assert f'name="{CELERP_EXPORT_FIELD}"' in page and 'type="checkbox"' in page


async def test_an_item_file_import_keeps_an_external_value_exactly(client, session):
    """The item file import (API and assistant) reads an external file exactly, on the
    gemstones demo company."""
    from celerp.services.demo import seed_demo_items
    from sqlalchemy import select
    from celerp.models.projections import Projection

    auth = await company_auth(session, uuid.uuid4(), uuid.uuid4())
    loc = await client.post("/companies/me/locations", headers=auth["headers"], json={
        "name": "Main", "type": "warehouse", "address": None, "is_default": True})
    assert loc.status_code == 200, loc.text
    await seed_demo_items(session, auth["company_id"], auth["user_id"], vertical="gemstones",
                          default_location_id=uuid.UUID(loc.json()["id"]))
    await session.commit()
    ctx = {"h": auth["headers"], "company_id": str(auth["company_id"]), "user_id": str(auth["user_id"])}
    sku = f"EXT-{uuid.uuid4().hex[:6]}"
    result = await _import(client, ctx, "file", [{"sku": sku, "name": EXTERNAL["name"], "quantity": "1", "sell_by": "piece"}])
    assert result["commit"].status_code == 200, result["commit"].text
    names = [p.state.get("name") for p in (await session.execute(select(Projection).where(
        Projection.company_id == auth["company_id"], Projection.entity_type == "item"))).scalars()
        if p.state.get("sku") == sku]
    assert names == [EXTERNAL["name"]]


@pytest.mark.parametrize("path, read, write", [
    ("/lists/list:Q-1/items/csv", "get_list", "patch_list"), ("/docs/doc:Q-1/items/csv", "get_doc", "patch_doc")])
async def test_line_items_from_an_external_file_keep_their_values_exactly(path, read, write):
    from httpx import ASGITransport, AsyncClient
    from ui.app import app as ui_app
    from ui.api_client import APIError
    doc = {"entity_id": "list:Q-1", "ref_id": "Q-1", "list_type": "quotation", "version": 3, "line_items": []}
    other = ({"get_doc": AsyncMock(side_effect=APIError(404, "Document not found"))} if read == "get_list"
             else {"get_list": AsyncMock(side_effect=AssertionError("lists API"))})
    written = AsyncMock(return_value={"event_id": "e1"})
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": make_test_token(role="owner")})
        with patch(f"ui.api_client.{read}", new=AsyncMock(return_value=doc)), \
             patch(f"ui.api_client.{write}", new=written), \
             patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})), \
             patch.multiple("ui.api_client", **other):
            r = await c.post(path, files={"file": ("lines.csv", b"description,quantity\n'=ABC,1\n")})
    assert r.status_code == 200, r.text
    assert [li["description"] for li in written.await_args.args[2]["line_items"]] == ["'=ABC"]


@pytest.mark.parametrize("path, read, write", [
    ("/lists/list:Q-1/items/csv", "get_list", "patch_list"), ("/docs/doc:Q-1/items/csv", "get_doc", "patch_doc")])
@pytest.mark.parametrize("celerp_export", [True, False])
async def test_exported_line_items_import_back_equal_only_as_a_celerp_export(path, read, write, celerp_export):
    """The line-items export quotes "-5% promo", "+66 hotline" and "=x" against formulas; the
    same page's import takes that quote off only when the user marks the file as a Celerp export."""
    from httpx import ASGITransport, AsyncClient
    from ui.app import app as ui_app
    from ui.api_client import APIError
    values = ["-5% promo", "+66 hotline", "=x"]
    doc = {"entity_id": "list:Q-1", "ref_id": "Q-1", "list_type": "quotation", "version": 3,
           "line_items": [{"description": v, "quantity": 1, "unit_price": 10} for v in values]}
    other = ({"get_doc": AsyncMock(side_effect=APIError(404, "Document not found"))} if read == "get_list"
             else {"get_list": AsyncMock(side_effect=AssertionError("lists API"))})
    written = AsyncMock(return_value={"event_id": "e1"})
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": make_test_token(role="owner")})
        with patch(f"ui.api_client.{read}", new=AsyncMock(return_value=doc)), \
             patch(f"ui.api_client.{write}", new=written), \
             patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})), \
             patch.multiple("ui.api_client", **other):
            exported = await c.get(path)
            assert exported.status_code == 200, exported.text
            r = await c.post(path, files={"file": ("items.csv", exported.content)},
                             data={CELERP_EXPORT_FIELD: "1"} if celerp_export else {})
    assert r.status_code == 200, r.text
    imported = [li["description"] for li in written.await_args.args[2]["line_items"]][len(values):]
    assert imported == (values if celerp_export else ["'" + v for v in values])


def test_the_line_items_import_offers_the_celerp_export_choice():
    """A draft document page offers the choice next to the line-items import, and its
    script sends the field the import reads."""
    from fasthtml.common import to_xml
    from ui.routes import documents
    page = to_xml(documents._doc_detail({"entity_id": "doc:Q-1", "doc_type": "quotation", "status": "draft",
                                          "line_items": []}))
    assert f'type="checkbox" name="{CELERP_EXPORT_FIELD}" value="1" id="csv-import-celerp-export"' in page
    assert "getElementById('csv-import-celerp-export')" in page


_DOORS = [("/lists/list:Q-1/items/csv", "get_list", "patch_list"), ("/docs/doc:Q-1/items/csv", "get_doc", "patch_doc")]


async def _post_lines(path: str, read: str, write: str, body: bytes):
    """POST a line-items CSV to one door; returns the response and the resource's patch mock."""
    from httpx import ASGITransport, AsyncClient
    from ui.app import app as ui_app
    from ui.api_client import APIError
    doc = {"entity_id": "list:Q-1", "ref_id": "Q-1", "list_type": "quotation", "version": 3, "line_items": []}
    other = ({"get_doc": AsyncMock(side_effect=APIError(404, "Document not found"))} if read == "get_list"
             else {"get_list": AsyncMock(side_effect=AssertionError("lists API"))})
    written = AsyncMock(return_value={"event_id": "e1"})
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": make_test_token(role="owner")})
        with patch(f"ui.api_client.{read}", new=AsyncMock(return_value=doc)), \
             patch(f"ui.api_client.{write}", new=written), \
             patch("ui.api_client.list_items", new=AsyncMock(return_value={"items": []})), \
             patch.multiple("ui.api_client", **other):
            r = await c.post(path, files={"file": ("lines.csv", body)})
    return r, written


@pytest.mark.parametrize("path, read, write", _DOORS)
@pytest.mark.parametrize("column", ["qty", "price", "discount", "tax_rate"])
@pytest.mark.parametrize("bad", ["12,50", "abc", "nan", "1e400"])
async def test_a_bad_number_in_any_column_refuses_the_file_naming_the_cell(path, read, write, column, bad):
    """Every numeric column of the line-items CSV reads through one parser: a cell that is
    not a finite number refuses the whole file, naming its row and column, and nothing is
    saved, even when an earlier row was good."""
    from ui.i18n import t
    good = {"qty": "2", "price": "12.5", "discount": "0", "tax_rate": "7"}
    rows = [{"description": "Widget", **good}, {"description": "Gadget", **good, column: bad}]
    r, written = await _post_lines(path, read, write, _csv(rows))
    assert r.status_code == 400, r.text
    assert r.json()["error"] == t("doc.csv_number_invalid", row=2, column=column, value=bad)
    written.assert_not_awaited()


@pytest.mark.parametrize("path, read, write", _DOORS)
@pytest.mark.parametrize("qty", ["0", "-2"])
async def test_a_quantity_not_above_zero_refuses_the_file(path, read, write, qty):
    from ui.i18n import t
    r, written = await _post_lines(path, read, write, f"description,qty\nWidget,{qty}\n".encode())
    assert r.status_code == 400, r.text
    assert r.json()["error"] == t("doc.csv_quantity_invalid", row=1, column="qty", value=qty)
    written.assert_not_awaited()


@pytest.mark.parametrize("path, read, write", _DOORS)
async def test_blank_number_cells_take_the_column_default(path, read, write):
    r, written = await _post_lines(path, read, write,
                                   b"description,qty,price,discount,tax_rate\nWidget,,12.5,,\n")
    assert r.status_code == 200, r.text
    (line,) = written.await_args.args[2]["line_items"]
    assert (line["quantity"], line["unit_price"], line["discount_pct"]) == (1, 12.5, 0)
