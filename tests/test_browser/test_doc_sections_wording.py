# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-068): the document page's sections read as the design says. Empty values read
"Not set", never "--"; an empty Files section names the kind of document; the History footer
counts events."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _TYPES, _doc

pytestmark = pytest.mark.browser

# A "--" the reader can see: an empty value's span is drawn as "Not set" by CSS (font-size 0 on the
# dashes, the word after them), so only a dash that keeps its size counts.
_DASHES = """() => [...document.querySelectorAll('.detail-pane, .doc-section, .section-card, .doc-summary-strip, .doc-meta-bar')]
  .flatMap(root => [...root.querySelectorAll('*')].filter(e => !e.closest('table.data-table, .doc-lines') && e.children.length === 0
                                                             && e.textContent.trim() === '--' && getComputedStyle(e).fontSize !== '0px')
  .map(e => (e.closest('[id]') || {}).id + ' :: ' + e.parentElement.outerHTML.slice(0, 160)))"""


@pytest.mark.parametrize("doc_type", _TYPES)
def test_empty_values_read_not_set(page, ui_server, api, doc_type):
    doc_id = _doc(api, doc_type, "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    page.evaluate("localStorage.setItem('celerp_detail_view','list')")
    page.reload(wait_until="load")
    assert page.evaluate(_DASHES) == []


@pytest.mark.parametrize("doc_type, noun", [("invoice", "invoice"), ("quotation", "sales quotation"),
                                            ("purchase_order", "purchase order"), ("credit_note", "credit memo")])
def test_an_empty_files_section_names_the_document(page, ui_server, api, doc_type, noun):
    doc_id = _doc(api, doc_type, "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "files")
    expect(page.locator(".detail-pane:visible [id^='files-section']")).to_contain_text(
        f"No files attached to this {noun}.")


def test_the_history_footer_counts_events(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "history")
    expect(page.locator(".history-count")).to_contain_text("events")
    assert page.locator(".history-count").inner_text().strip().startswith("Showing ")


def test_files_and_internal_show_in_their_tab_without_another_click(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "files")
    expect(page.locator("#dv-pane-files [id^='file-drop-zone-'], #dv-pane-files .file-drop-zone").first).to_be_visible()
    expect(page.locator("#dv-pane-files .data-table, #dv-pane-files .empty-section").first).to_be_visible()
    open_tab(page, "internal")
    pane = page.locator("#dv-pane-internal")
    expect(pane).to_contain_text("Not visible to the customer")
    expect(pane.locator("#notes-section-" + doc_id.replace(":", "-"))).to_be_visible()
    expect(pane.locator(".doc-internal")).to_have_count(0)
