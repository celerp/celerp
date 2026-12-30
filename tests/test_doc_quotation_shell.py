# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-099: a quotation opened as a document sits under Quotations (breadcrumb Dashboard >
Quotations > the quotation, the Quotations menu entry lit), its party card owes nothing (no
Outstanding), and a draft's "This file is a Celerp export" choice lives in the line-items import
control, not loose in the header."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.documents import _doc_detail, _doc_nav_key, _doc_section_label, _doc_section_url


def _quotations_menu_entry() -> dict:
    path = Path(__file__).resolve().parents[1] / "default_modules" / "celerp-docs" / "__init__.py"
    spec = importlib.util.spec_from_file_location("_celerp_docs_manifest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return next(n for n in mod.PLUGIN_MANIFEST["slots"]["nav"] if n["label_key"] == "nav.lists_quotations")


def test_a_quotation_sits_under_the_quotations_menu_entry():
    entry = _quotations_menu_entry()
    assert _doc_section_label("quotation") == t(entry["label_key"])
    assert _doc_section_url("quotation") == entry["href"]
    assert _doc_nav_key("quotation") == entry["key"]


def test_other_types_keep_their_own_section():
    assert _doc_section_url("invoice") == "/docs?type=invoice"
    assert _doc_nav_key("invoice") == "invoices"
    assert _doc_section_label("invoice") == t("nav.invoices")


def _doc(doc_type: str, status: str = "awaiting_payment") -> dict:
    return {"entity_id": "doc:Q-1", "id": "doc:Q-1", "ref_id": "Q-1", "doc_type": doc_type, "status": status,
            "contact_id": "contact:c1", "contact_name": "Acme", "currency": "USD", "total": 100,
            "amount_outstanding": 100, "line_items": []}


def test_a_quotation_party_card_shows_no_outstanding():
    assert t("doc.outstanding") not in to_xml(_doc_detail(_doc("quotation", "draft")))
    assert t("doc.outstanding") in to_xml(_doc_detail(_doc("invoice")))


def test_the_celerp_export_choice_lives_in_the_import_control():
    soup = BeautifulSoup(to_xml(_doc_detail(_doc("quotation", "draft"))), "html.parser")
    box = soup.select_one("#csv-import-celerp-export")
    menu = box.find_parent("details")
    assert menu is not None and "doc-more" in menu["class"], "the choice sits in the import menu"
    assert menu.summary["title"] == t("doc.import_line_items_csv")
    # The menu starts the import (the hidden file input) once the choice is made.
    assert menu.select_one("button[onclick*='csv-import-input']") is not None
    # Nothing in the header shows the choice outside it.
    header = soup.select_one(".doc-actions-print")
    loose = [lbl for lbl in header.find_all("label") if not lbl.find_parent("details")]
    assert not loose, loose
