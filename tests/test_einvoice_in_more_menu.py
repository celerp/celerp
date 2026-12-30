# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The UBL and CII e-invoice downloads of an invoice or credit note sit in the header's More menu,
not in the print group: the same two links, on the same documents as before."""
from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from celerp.exchange.en16931 import TYPE_CODES as EINVOICE_TYPE_CODES
from ui.i18n import t
from ui.routes.documents import _doc_detail

LINE = {"line_id": "l-1", "description": "Fee", "quantity": 1, "unit_price": 100.0}
HREFS = ["/docs/doc:d-1/ubl.xml", "/docs/doc:d-1/cii.xml"]


def _page(doc_type: str, status: str = "draft", **kwargs) -> BeautifulSoup:
    doc = {"id": "doc:d-1", "entity_id": "doc:d-1", "doc_type": doc_type, "status": status, "currency": "USD",
           "subtotal": 100.0, "total": 100.0, "line_items": [LINE]}
    return BeautifulSoup(to_xml(_doc_detail(doc, **kwargs)), "html.parser")


def _einvoice_links(root) -> list:
    return [a for a in root.select("a[href]") if a["href"].endswith((".xml",))] if root else []


@pytest.mark.parametrize("doc_type", sorted(EINVOICE_TYPE_CODES))
@pytest.mark.parametrize("status", ["draft", "final", "void"])
@pytest.mark.parametrize("role", ["owner", "viewer"])
def test_the_downloads_are_in_the_more_menu(doc_type, status, role):
    page = _page(doc_type, status, role=role)
    in_menu = _einvoice_links(page.select_one(".doc-actions-left .doc-more > .doc-more-menu"))
    assert [a["href"] for a in in_menu] == HREFS
    assert [a.get_text(strip=True) for a in in_menu] == [t("doc.download_ubl"), t("doc.download_cii")]
    assert [a["title"] for a in in_menu] == [t("doc.download_ubl_tip"), t("doc.download_cii_tip")]
    # Once each on the page, and nowhere in the print group.
    assert len(_einvoice_links(page)) == 2
    assert not _einvoice_links(page.select_one(".doc-actions-print"))


@pytest.mark.parametrize("doc_type", ["purchase_order", "bill", "memo"])
def test_a_type_not_sent_as_an_e_invoice_offers_none(doc_type):
    assert doc_type not in EINVOICE_TYPE_CODES
    assert not _einvoice_links(_page(doc_type))


def test_a_page_without_the_print_group_offers_none():
    """An agreement's page hides print and PDF; the downloads were hidden with them and still are."""
    assert not _einvoice_links(_page("invoice", suppress_pdf=True))


def test_a_list_offers_none():
    doc = {"id": "list:q-1", "entity_id": "list:q-1", "entity_type": "list", "doc_type": "list", "list_type": "quotation",
           "status": "draft", "currency": "USD", "subtotal": 100.0, "total": 100.0, "line_items": [LINE]}
    assert not _einvoice_links(BeautifulSoup(to_xml(_doc_detail(doc)), "html.parser"))
