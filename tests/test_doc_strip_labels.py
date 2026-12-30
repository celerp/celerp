# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-064: the summary strip's labels read alike on every document type (no label ends with a
colon when its neighbours do not), and a vendor's document never calls its reference the
customer's."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Span, to_xml

from ui.i18n import t
from ui.routes.documents import _doc_summary_strip

_TYPES = ("quotation", "invoice", "bill", "memo", "consignment_in", "credit_note", "purchase_order")


def _labels(doc_type: str) -> list[str]:
    doc = {"doc_type": doc_type, "issue_date": "2026-12-01", "total": 10, "line_items": []}
    html = to_xml(_doc_summary_strip(doc, "USD", lambda field, value: Span(value or ""), 0))
    return [d.get_text(strip=True) for d in BeautifulSoup(html, "html.parser").select(".meta-label")]


@pytest.mark.parametrize("doc_type", _TYPES)
def test_no_strip_label_ends_with_a_colon(doc_type):
    labels = _labels(doc_type)
    assert labels and not [x for x in labels if x.endswith((":", "："))], labels


@pytest.mark.parametrize("doc_type", ("bill", "consignment_in"))
def test_a_vendor_document_does_not_call_its_reference_the_customers(doc_type):
    labels = _labels(doc_type)
    assert labels[0] == t("label.reference"), labels
    assert t("doc.reference").rstrip(":") not in labels


@pytest.mark.parametrize("doc_type", ("invoice", "memo", "quotation"))
def test_a_customer_document_keeps_the_customer_reference(doc_type):
    assert _labels(doc_type)[0] == t("doc.reference").rstrip(":")
