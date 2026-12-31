# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Text files as spreadsheet programs around the world save them: separated by semicolons or tabs,
with a decimal comma, or in an encoding that is not Unicode. What was read differently from how the
file writes it is said on every step, and letters nobody can tell for certain are asked about."""

from __future__ import annotations

import re

import pytest
from httpx import ASGITransport, AsyncClient

import celerp.main
import ui.config
from celerp.importers import tabular
from ui import api_client as api
from ui.app import app as ui_app
from ui.i18n import t


def _read(text: str | bytes, name: str = "items.csv", **kw):
    notes: list[dict] = []
    data = text if isinstance(text, bytes) else text.encode()
    cols, rows, _ = tabular.read_table_at_header(data, name, notes=notes, **{"header_row": 0, **kw})
    return cols, rows, [n["message_key"] for n in notes]


@pytest.mark.parametrize("name,text", [
    ("a.csv", "name;quantity\nRing;2\nPin, gold;3\n"),
    ("a.csv", "name\tquantity\nRing\t2\nPin, gold\t3\n"),
    ("a.tsv", "name\tquantity\nRing\t2\nPin, gold\t3\n"),
    ("a.txt", 'name,quantity\nRing,2\n"Pin, gold",3\n'),
])
def test_the_separator_is_read_from_the_file(name, text):
    assert _read(text, name)[:2] == (["name", "quantity"], [{"name": "Ring", "quantity": "2"},
                                                            {"name": "Pin, gold", "quantity": "3"}])


@pytest.mark.parametrize("text,cols", [
    ("name,note\nRing,a;b;c\nPin,d;e;f\n", ["name", "note"]),
    ("tags\nred;blue\n", ["tags"]),
    ('name,note\n"Ring","a;b"\n', ["name", "note"]),
])
def test_semicolons_inside_the_cells_of_a_comma_file_separate_nothing(text, cols):
    assert _read(text)[0] == cols


def test_a_very_long_quoted_cell_never_breaks_a_good_comma_file():
    long = "x;\"\"" + "y" * 100_000 + "\n"
    cols, rows, _ = _read('name,note\nRing,"' + long * 1 + '"\nPin,b\n')
    assert cols == ["name", "note"] and len(rows) == 2


def test_a_decimal_comma_is_read_and_said():
    _, rows, notes = _read("sku;name;price;total\n1,5;Ring 1,5;1,50;1.234,50\n2;Pin;2;1.000\n")
    assert rows == [{"sku": "1,5", "name": "Ring 1,5", "price": "1.50", "total": "1234.50"},
                    {"sku": "2", "name": "Pin", "price": "2", "total": "1000"}]
    assert notes == ["import.note_decimal_comma"]


@pytest.mark.parametrize("text,notes", [
    ("name;price\nRing;1,50\nPin;2.5\n", []),                                    # contradicted
    ("name;price\nRing;1,234\n", ["import.note_unclear_figures"]),               # decimals or thousands
    ("name;price\nRing;1.234\n", ["import.note_unclear_figures"]),
    ('name,price\nRing,"1,50"\n', []),                                           # not a semicolon file
])
def test_a_figure_that_could_mean_two_numbers_is_left_as_written(text, notes):
    _, rows, said = _read(text)
    assert rows[0]["price"] in text and said == notes


def test_a_reader_that_shows_no_notes_changes_no_figure():
    assert tabular.read_table(b"name;price\nRing;1,50\n", "a.csv")[1] == [{"name": "Ring", "price": "1,50"}]


def test_utf_16_is_read_for_certain():
    for encoding in ("utf-16-le", "utf-16-be"):
        assert _read("\ufeffname\tquantity\nแหวน\t2\n".encode(encoding), "a.txt")[1] == [{"name": "แหวน", "quantity": "2"}]


@pytest.mark.parametrize("encoding,word", [
    ("cp1252", "Café"), ("cp874", "แหวนทองคำ"), ("cp1251", "Кольцо золотое"), ("cp1253", "Δαχτυλίδι"),
])
def test_other_letters_are_asked_with_the_words_of_the_file_and_never_garbled(encoding, word):
    data = f"name,quantity\n{word},2\n".encode(encoding)
    with pytest.raises(tabular.TabularError) as asked:
        _read(data)
    offered = asked.value.encodings
    assert word.split()[0] in offered[encoding] and len(offered) > 1
    assert _read(data, encoding=encoding)[1] == [{"name": word, "quantity": "2"}]


def test_the_likelier_readings_come_first():
    with pytest.raises(tabular.TabularError) as asked:
        _read("name\nแหวนทองคำและต่างหู\n".encode("cp874"))
    assert list(asked.value.encodings).index("cp874") < list(asked.value.encodings).index("cp1252")


def test_a_file_that_is_no_text_is_refused_without_a_choice():
    with pytest.raises(tabular.TabularError) as refused:
        _read(b"\x00\x01\xff\xfe\x02")
    assert refused.value.code == "encoding" and not refused.value.encodings


@pytest.fixture
async def pages(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(ui.config, "API_BASE", "http://api")
    for name in ("_get_bulk_transport", "_get_transport"):
        monkeypatch.setattr(api, name, lambda: ASGITransport(app=celerp.main.app))
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui", follow_redirects=True) as c:
        c.cookies.update({"celerp_token": auth["headers"]["Authorization"].split()[1]})
        yield c


def _ref(html: str) -> str:
    return re.search(r'name="csv_ref" value="([^"]+)"', html).group(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("steps,text,mapping", [
    ("/inventory/import", "name;sell_by;quantity;cost_price\nCafé;piece;1,5;2,50\n",
     {"name": "name", "sell_by": "sell_by", "quantity": "quantity", "cost_price": "cost_price"}),
    ("/crm/import/contacts", "name;credit_limit\nCafé;2,50\n", {"name": "name", "credit_limit": "credit_limit"}),
    ("/settings/import/taxes", "name;rate\nCafé;2,50\n", {"name": "name", "rate": "rate"}),
])
async def test_the_letters_are_chosen_and_the_decimal_comma_is_said_through_to_the_review(pages, steps, text, mapping):
    asked = await pages.post(f"{steps}/preview", files={"csv_file": ("a.csv", text.encode("cp1252"))})
    assert 'name="encoding"' in asked.text and "Café" in asked.text
    source = re.search(r'name="source_ref" value="([^"]+)"', asked.text).group(1)
    mapped = await pages.post(f"{steps}/preview", data={"source_ref": source, "encoding": "cp1252"})
    said = t("import.note_decimal_comma", written="{w}", read="{r}", columns="{c}").split("{w}")[0]
    assert said in mapped.text and "Café" in mapped.text
    review = await pages.post(f"{steps}/mapped", data={
        "csv_ref": _ref(mapped.text), **{f"map__{k}": v for k, v in mapping.items()}})
    assert review.status_code == 200 and said in review.text and "2.50" in review.text
