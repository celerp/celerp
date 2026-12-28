# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""What the manufacturing pages call a production order and a bill of materials."""
import json
from pathlib import Path

from fasthtml.common import to_xml

from ui.routes.documents import _doc_summary_line

_EN = json.loads((Path(__file__).parents[1] / "ui/locales/en.json").read_text(encoding="utf-8"))


def test_production_order_count_is_spelled_once_plural():
    line = to_xml(_doc_summary_line({"type": "production_order"}, {}, {}))
    assert ">Production Orders: 0<" in line


def test_the_pages_say_bill_of_materials_not_recipe():
    """The tool.* texts describe the API to an assistant; every other text is read on a page."""
    assert [k for k, v in _EN.items() if not k.startswith("tool.") and "recipe" in v.lower()] == []
