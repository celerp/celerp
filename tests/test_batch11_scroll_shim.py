# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary

from pathlib import Path

from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.components.table import data_table


def test_tall_table_renders_css_sized_top_scroll_shim():
    rows = [{"id": str(i), "name": f"Item {i}"} for i in range(11)]
    table = data_table([{"key": "name", "label": "Name", "type": "text"}], rows)
    shim = BeautifulSoup(to_xml(table), "html.parser").select_one(".table-top-scroll > .table-scroll-shim")
    assert shim is not None and "style" not in shim.attrs
    css = Path(__file__).resolve().parents[1] / "ui/static/app.css"
    assert ".table-scroll-shim { height: 1px; }" in css.read_text()
