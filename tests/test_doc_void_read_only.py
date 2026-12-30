# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-078: a void document's page is read-only, so it is changed only after Unvoid (the way back
the API names for a void document). It opens no click-to-edit cell or picker: party cards, dates,
currency, reference, number and line cells read as plain values, on every type."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from ui.routes.documents import _doc_detail

_EDIT = re.compile(r'hx-get="/(?:docs|lists)/[^"]+/(?:line/[^"]+/)?field/[^"]+/edit"')
_PICK = re.compile(r'hx-patch="/(?:docs|lists)/[^"]+/field/')


def _doc(doc_type: str, status: str) -> dict:
    doc = {"entity_id": "doc:V-1", "id": "doc:V-1", "ref_id": "V-1", "doc_type": doc_type, "status": status,
           "issue_date": "2026-12-01", "due_date": "2026-12-31", "contact_id": "contact:c1",
           "contact_name": "Acme", "currency": "EUR", "total": 10,
           "line_items": [{"line_id": "l1", "description": "Ring", "quantity": 1, "unit_price": 10,
                           "account_code": "5000"}],
           "company_name": "Seller Co", "company_address": "1 Main St"}
    if doc_type == "list":
        doc |= {"entity_id": "list:V-1", "id": "list:V-1", "list_type": "quotation"}
    return doc


_LOCATIONS = [{"id": "loc1", "name": "Main", "address": "1 Main St"}]


@pytest.mark.parametrize("doc_type", ["invoice", "credit_note", "bill", "memo", "debit_note", "quotation", "list"])
def test_a_void_document_opens_no_editor(doc_type):
    html = to_xml(_doc_detail(_doc(doc_type, "void"), company_locations=_LOCATIONS, company_currency="USD"))
    assert not _EDIT.findall(html), _EDIT.findall(html)
    assert not _PICK.findall(html), _PICK.findall(html)
    # The values are still shown.
    assert "Acme" in html and "Seller Co" in html and "1 Main St" in html and "Ring" in html


def test_an_issued_document_keeps_its_editable_cells():
    html = to_xml(_doc_detail(_doc("invoice", "awaiting_payment"), company_locations=_LOCATIONS, company_currency="USD"))
    assert _EDIT.search(html)
