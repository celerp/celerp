# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A draft line's quantity and discount read in one format, the one an edit leaves: a whole
number without a trailing .0 ("1", not "1.0"), a real decimal kept ("1.5")."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml


def _field(page: str, name: str) -> list[str]:
    return re.findall(rf'<input type="number" value="([^"]*)"[^>]*data-name="{name}"', page)


@pytest.mark.parametrize("doc_type", ["purchase_order", "invoice", "quotation", "bill"])
def test_a_draft_line_shows_whole_numbers_without_a_trailing_zero(doc_type):
    from ui.routes import documents

    doc = {"id": f"doc:{doc_type}", "entity_id": f"doc:{doc_type}", "doc_type": doc_type, "status": "draft",
           "line_items": [{"sku": "NF-1", "description": "Ring", "quantity": 1.0, "unit_price": 10, "discount_pct": 5.0},
                          {"sku": "NF-2", "description": "Chain", "quantity": 1.5, "unit_price": 10, "discount_pct": 12.5}]}
    page = to_xml(documents._doc_detail(doc))
    # The last two fields are the lines' (the blank row a new line copies comes first).
    assert _field(page, "quantity")[-2:] == ["1", "1.5"]
    assert _field(page, "discount_pct")[-2:] == ["5", "12.5"]
