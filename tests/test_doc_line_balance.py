# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-067: the Returns and Receipts tab figures, read from the document's own lines."""
from __future__ import annotations

from fasthtml.common import to_xml

from ui.routes.documents import _line_balance_section


def _cells(html: str) -> list[str]:
    import re
    return re.findall(r'<td class="cell--number">([^<]*)</td>', html)


def test_memo_counts_what_is_no_longer_out_as_back():
    doc = {"doc_type": "memo", "status": "final", "line_items": [
        {"sku": "A", "name": "Ring", "quantity": 5, "out_quantity": 2},
        {"sku": "B", "name": "Pin", "quantity": 1, "out_quantity": 1}]}
    html = to_xml(_line_balance_section(doc))
    assert _cells(html)[:3] == ["5", "3", "2"]
    assert "Sent 6, 3 came back; 3 still out" in html


def test_part_quantities_add_up_without_float_noise():
    doc = {"doc_type": "purchase_order", "status": "sent", "line_items": [
        {"sku": "A", "name": "Wire", "quantity": 10, "quantity_received": 9.9},
        {"sku": "B", "name": "Chain", "quantity": 0.2, "quantity_received": 0.1}]}
    assert _cells(to_xml(_line_balance_section(doc))) == ["10", "9.9", "0", "0.1", "0.2", "0.1", "0", "0.1",
                                                          "10.2", "10", "0", "0.2"]


def test_consignment_in_holds_what_it_did_not_send_back():
    doc = {"doc_type": "consignment_in", "status": "received", "line_items": [
        {"sku": "A", "name": "Ring", "quantity": 4, "quantity_received": 4, "quantity_sent_back": 1}]}
    html = to_xml(_line_balance_section(doc))
    assert _cells(html)[:3] == ["4", "1", "3"]
    assert "Received 4, sent back 1; 3 still held" in html


def test_nothing_moved_reads_as_an_empty_section_and_other_types_have_none():
    draft_memo = {"doc_type": "memo", "status": "draft", "line_items": [{"sku": "A", "quantity": 2}]}
    assert "empty-section" in to_xml(_line_balance_section(draft_memo))
    assert _line_balance_section({"doc_type": "invoice", "line_items": [{"sku": "A", "quantity": 1}]}) == ""


def test_a_tax_names_its_rate_once():
    from ui.routes.documents import _tax_with_rate
    assert _tax_with_rate("VAT 7%", 7) == "VAT 7%"
    assert _tax_with_rate("VAT", 7.0) == "VAT 7%"
    assert _tax_with_rate("GST", 7.5) == "GST 7.5%"


def test_returned_goods_read_in_the_lines_own_unit():
    """Two boxes of 12 came in and 12 pieces went back: one box went back, one is still held."""
    doc = {"doc_type": "consignment_in", "status": "partial_returned", "line_items": [
        {"sku": "A", "name": "Ring", "unit": "box", "quantity": 2, "quantity_received": 2,
         "quantity_sent_back": 12, "quantity_brought_in": 24}]}
    html = to_xml(_line_balance_section(doc))
    assert [c.split()[0] for c in _cells(html)[:3]] == ["2", "1", "1"]
    assert "Received 2, sent back 1; 1 still held" in html


def test_returned_goods_nobody_can_trace_show_no_figure():
    doc = {"doc_type": "consignment_in", "status": "partial_returned", "returned_items": [{"quantity_returned": 1}],
           "line_items": [{"sku": "A", "name": "Ring", "quantity": 4, "quantity_received": 4}]}
    html = to_xml(_line_balance_section(doc))
    assert html.count("cell-empty") == 4 and "doc-line-balance\">" not in html.replace('id="doc-line-balance">', "")


def test_a_freight_line_never_blanks_the_goods_returned():
    doc = {"doc_type": "purchase_order", "status": "partial_returned", "returned_items": [{"quantity_returned": 3}],
           "line_items": [{"sku": "R", "name": "Ring", "quantity": 10, "quantity_received": 10,
                           "quantity_sent_back": 3, "quantity_brought_in": 10},
                          {"name": "Freight", "receive_as": "expense", "quantity": 1, "quantity_received": 1}]}
    html = to_xml(_line_balance_section(doc))
    assert "cell-empty" not in html and 'class="doc-line-balance"' in html
