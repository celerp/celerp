# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Where the country localization meets the redesigned pages: a draft issued elsewhere keeps its
two actions in the header, a list page offers no control that saves to a document, a void document
names no amount payable, and the tax upgrade notice closes like the notices beside it."""
from __future__ import annotations

import re

import pytest
from fasthtml.common import to_xml

from ui.routes import dashboard
from ui.routes.documents import _doc_detail

LINE = {"line_id": "l-1", "description": "Fee", "quantity": 1, "unit_price": 100.0}


def _page(**doc) -> str:
    return to_xml(_doc_detail({"id": "doc:inv-1", "entity_id": "doc:inv-1", "doc_type": "invoice", "status": "draft",
                               "currency": "USD", "subtotal": 100.0, "total": 100.0, "line_items": [LINE], **doc}))


def test_a_draft_issued_elsewhere_keeps_its_two_actions_in_the_header():
    html = _page(issued_in="quickbooks")
    header, menu = html.split('class="doc-more-menu"', 1)
    assert header.count("provenance=report") == 2, header[-1500:]
    assert "provenance=report" not in menu.split("</details>", 1)[0]
    assert len(re.findall(r'class="btn btn--primary"', header)) == 1


@pytest.mark.parametrize("list_type", ["quotation", "transfer"])
def test_a_list_page_offers_no_control_that_saves_to_a_document(monkeypatch, list_type):
    """A list is no document: nothing on its page reads or saves through /docs/{list id}, which
    answers 404. That covers the country fields, the tax choices and the sender's address."""
    from ui.components import pack_fields

    monkeypatch.setattr(pack_fields, "effective_field_schema",
                        lambda settings, entity="item": [{"key": "zz_series", "label": "Series"}] if entity == "document" else [])
    html = to_xml(_doc_detail({"id": "list:q-1", "entity_id": "list:q-1", "entity_type": "list", "doc_type": "list",
                               "list_type": list_type, "status": "draft", "currency": "USD", "subtotal": 100.0,
                               "total": 100.0, "shipping": 5.0, "prices_include_tax": True, "line_items": [LINE]},
                              company_locations=[{"id": "loc-1", "name": "Main", "address": "1 Road"}]))
    assert not re.findall(r'hx-[a-z]+="/docs/list:[^"]*"', html)
    assert 'id="doc-prices-include-tax"' not in html and "Prices include tax" not in html


def test_a_void_document_names_no_amount_payable():
    issued = _page(status="final", withheld=3.0, amount_due=97.0)
    void = _page(status="void", withheld=3.0, amount_due=97.0)
    assert 'id="doc-amount-payable"' in issued and 'id="doc-amount-payable"' not in void


def test_the_tax_upgrade_notice_closes_like_the_notices_beside_it(monkeypatch):
    monkeypatch.setattr(dashboard, "tax_upgrade_links", lambda settings: ["Check your tax codes"])
    html = to_xml(dashboard._tax_upgrade_banner({}, "owner"))
    close = re.search(r"<button[^>]*>", html).group(0)
    assert 'class="hint-close"' in close and "/settings/taxes/upgrade-notice/dismiss" in close
    assert 'aria-label="Dismiss"' in close and "title=" not in close
