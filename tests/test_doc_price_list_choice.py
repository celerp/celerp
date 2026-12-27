"""The price lists a draft offers for its lines."""

import re

import pytest
from fasthtml.common import to_xml

from ui.routes.documents import _doc_detail

_LISTS = [{"name": "Retail"}, {"name": "Wholesale"}, {"name": "Cost"}]


def _offered(doc_type: str, **fields) -> list[str]:
    doc = {"entity_id": "doc:1", "doc_type": doc_type, "status": "draft", "ref_id": "D-1", "line_items": [], **fields}
    html = to_xml(_doc_detail(doc, price_lists=_LISTS))
    select = re.search(r'<select[^>]*id="doc-price-list".*?</select>', html, re.S)
    return re.findall(r'<option value="([^"]*)"', select.group(0)) if select else []


@pytest.mark.parametrize("doc_type", ["invoice", "proforma", "memo", "credit_note"])
def test_a_sales_document_does_not_offer_cost(doc_type):
    assert _offered(doc_type) == ["Retail", "Wholesale"]


def test_a_quotation_does_not_offer_cost():
    assert _offered("list", list_type="quotation") == ["Retail", "Wholesale"]


def test_a_draft_already_priced_at_cost_still_names_it():
    assert _offered("invoice", price_list="Cost") == ["Retail", "Wholesale", "Cost"]


@pytest.mark.parametrize("doc_type", ["purchase_order", "bill", "debit_note", "consignment_in"])
def test_a_supplier_document_offers_no_sales_price_list(doc_type):
    assert _offered(doc_type) == []
