# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Hand-kept sheets: formula cells, repeated or missing column names, and a row with an extra
comma. The file is read, and what was read differently from how the file writes it is said."""

from __future__ import annotations

import io
import re
import zipfile
from html import escape
from unittest.mock import AsyncMock

import openpyxl
import pytest

from celerp.importers import tabular
from test_import_text_files import _ref, pages  # noqa: F401 (pages is a fixture)
from ui.i18n import t


def _workbook(rows: list[list], saved: dict[str, str] | None = None) -> bytes:
    """A workbook whose formula cells hold the results in ``saved`` (cell name to cell XML after
    the formula), as a spreadsheet program writes them; openpyxl itself saves none."""
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    source, out = zipfile.ZipFile(buffer), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            body = source.read(info.filename).decode()
            if info.filename.startswith("xl/worksheets/"):
                for cell, (kind, value) in (saved or {}).items():
                    body, n = re.subn(rf'<c r="{cell}"[^>]*>(<f>.*?</f>)<v\s*/>|<c r="{cell}"[^>]*>(<f>.*?</f>)<v></v>',
                                      lambda m: f'<c r="{cell}" t="{kind}">{m[1] or m[2]}<v>{value}</v>', body)
                    assert n == 1, body
            target.writestr(info, body)
    return out.getvalue()


def _read(data: str | bytes, name: str | None = None):
    notes: list[dict] = []
    raw = data.encode() if isinstance(data, str) else data
    cols, rows, _ = tabular.read_table_at_header(
        raw, name or ("a.csv" if isinstance(data, str) else "a.xlsx"), header_row=0, notes=notes)
    return cols, rows, {n["message_key"]: n.get("params") or n for n in notes}


def test_a_formula_cell_takes_the_result_the_spreadsheet_saved_and_says_so():
    data = _workbook([["sku", "qty", "total"], ["A", 2, "=B2*1.5"], [None, None, None], ["B", 1, '="x"&"y"']],
                     {"C2": ("n", "3"), "C4": ("str", "xy")})
    _, rows, notes = _read(data)
    assert [r["total"] for r in rows] == ["3", "xy"]
    assert list(notes) == ["import.note_formula"] and "C" in str(notes["import.note_formula"])


@pytest.mark.parametrize("saved", [{}, {"B3": ("e", "#DIV/0!")}], ids=["never_calculated", "error_result"])
def test_a_formula_without_a_result_leaves_only_that_cell_empty(saved):
    _, rows, notes = _read(_workbook([["sku", "qty"], ["A", 2], ["B", "=1/0"]], saved))
    assert rows == [{"sku": "A", "qty": "2"}, {"sku": "B", "qty": ""}]
    assert list(notes) == ["import.note_formula_empty"] and "B3" in str(notes)


def test_text_that_starts_with_an_equals_sign_stays_text():
    book = openpyxl.Workbook()
    book.active.append(["sku", "note"])
    book.active.append(["A", "x"])
    book.active["B2"].value = "=not a formula"
    book.active["B2"].data_type = "s"
    buffer = io.BytesIO()
    book.save(buffer)
    _, rows, notes = _read(buffer.getvalue())
    assert rows == [{"sku": "A", "note": "=not a formula"}] and notes == {}


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_repeated_and_missing_names_get_a_name_to_map_or_skip(fmt):
    cells = [["sku", "price", "price", None, None, "price (2)"], ["A", "1", "2", "x", None, "3"]]
    data = ("\n".join(",".join(c or "" for c in r) for r in cells) if fmt == "csv" else _workbook(cells))
    cols, rows, notes = _read(data)
    assert cols == ["sku", "price", "price (3)", "Column D", "price (2)"]
    assert list(rows[0].values()) == ["A", "1", "2", "x", "3"]
    assert list(notes) == ["import.note_headings"] and "price (3), Column D" in str(notes)


def test_the_empty_one_of_two_columns_with_one_name_is_not_kept():
    assert _read("sku,price,price\nA,,2\n") == (["sku", "price"], [{"sku": "A", "price": "2"}], {})


def test_a_row_with_an_extra_comma_stops_only_that_row():
    _, rows, notes = _read("sku,price,note\nA,1,x\n\nB,1,234,y\nC,3,z\n")
    assert [r["sku"] for r in rows] == ["A", "C"]
    assert list(notes) == ["import.note_long_rows"] and "4" in str(notes)


def test_a_last_column_most_rows_fill_is_a_column_without_a_name():
    cols, rows, notes = _read("sku,name\nA,Ring,1\nB,Pin,2\nC,Cup\n")
    assert cols == ["sku", "name", "Column C"] and len(rows) == 3 and list(notes) == ["import.note_headings"]


def test_a_note_beside_a_workbook_table_shifts_no_cell_so_its_row_stays():
    cols, rows, _ = _read(_workbook([["sku", "name"], ["A", "Ring"], ["B", "Pin", "check"], ["C", "Cup"]]))
    assert cols == ["sku", "name", "Column C"] and [r["sku"] for r in rows] == ["A", "B", "C"]


def test_a_reader_that_shows_no_notes_still_refuses_what_it_could_not_say():
    for data, name, code in ((b"a,a\n1,2\n", "a.csv", "duplicate_header"), (b"a,b\n1,2,3\n", "a.csv", "extra_columns"),
                             (_workbook([["a"], ["=1+1"]]), "a.xlsx", "formula")):
        with pytest.raises(tabular.TabularError) as err:
            tabular.read_table(data, name)
        assert err.value.code == code


@pytest.mark.asyncio
async def test_the_mapping_and_review_pages_say_what_was_named_and_left_out(pages):
    text = "name,sell_by,quantity,cost_price,cost_price\nRing,piece,1,2,7\nBrooch-9,piece,1,234,5,6\nCup,piece,3,4,8\n"
    mapped = await pages.post("/inventory/import/preview", files={"csv_file": ("a.csv", text.encode())})
    named = escape(t("import.note_headings", columns="cost_price (2)"))
    left_out = escape(t("import.note_long_rows", rows="3"))
    assert named in mapped.text and left_out in mapped.text and "map__cost_price (2)" in mapped.text
    review = await pages.post("/inventory/import/mapped", data={
        "csv_ref": _ref(mapped.text), "map__name": "name", "map__sell_by": "sell_by", "map__quantity": "quantity",
        "map__cost_price": "__skip__", "map__cost_price (2)": "cost_price"})
    assert review.status_code == 200 and named in review.text and left_out in review.text
    assert "Ring" in review.text and "Cup" in review.text and "Brooch-9" not in review.text


@pytest.mark.asyncio
async def test_the_result_names_the_rows_of_the_file_that_were_left_out(pages, monkeypatch):
    """An import whose file had a row left out for an extra comma never reads as complete."""
    monkeypatch.setattr("ui.api_client.batch_import", AsyncMock(return_value={"created": 2, "skipped": 0, "errors": []}))
    text = "name,email\nAda,ada@x.example\nBo,bo@x.example,stray\nCy,cy@x.example\n"
    mapped = await pages.post("/crm/import/contacts/preview", files={"csv_file": ("c.csv", text.encode())})
    review = await pages.post("/crm/import/contacts/mapped", data={
        "csv_ref": _ref(mapped.text), "map__name": "name", "map__email": "email"})
    result = await pages.post("/crm/import/contacts/confirm", data={"csv_ref": _ref(review.text)})
    assert 'class="import-card-value">2<' in result.text
    assert escape(t("import.note_long_rows", rows="3")) in result.text
