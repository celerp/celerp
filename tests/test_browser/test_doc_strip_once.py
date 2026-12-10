# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-064): a document's key facts show once. The summary strip carries the
reference and the dates; the old meta bar under it keeps only the document number."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .test_doc_header import _TYPES, _doc

pytestmark = pytest.mark.browser

_STRIP_TYPES = [t for t in _TYPES if t != "consignment_out"]


@pytest.mark.parametrize("doc_type", _STRIP_TYPES)
def test_no_fact_shows_twice(page, ui_server, api, doc_type):
    doc_id = _doc(api, doc_type, "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    strip = page.locator(".doc-summary-strip")
    expect(strip).to_be_visible()
    labels = page.locator(".doc-summary-strip .meta-label, .doc-meta-bar .meta-label").all_inner_texts()
    norm = [l.strip().rstrip(":").lower() for l in labels]
    assert len(norm) == len(set(norm)), norm


def test_the_document_number_is_still_editable_on_an_issued_invoice(page, ui_server, api):
    doc_id = _doc(api, "invoice", "issued")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    bar = page.locator(".doc-meta-bar")
    expect(bar).to_be_visible()
    assert bar.locator(".meta-cell").count() == 1
    expect(bar.locator(".editable-cell")).to_have_count(1)


@pytest.mark.parametrize("width", [1440, 390])
def test_every_fact_starts_under_its_label(page, ui_server, api, width):
    """A click-to-edit value (the reference, the dates) starts where its label does, as a plain
    value (payment terms, the total) does: the cell's hover chip may reach past it, the text not."""
    page.set_viewport_size({"width": width, "height": 900})
    doc_id = _doc(api, "invoice", "draft")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    expect(page.locator(".doc-summary-strip")).to_be_visible()
    offsets = page.evaluate("""() => [...document.querySelectorAll('.doc-summary-strip .doc-summary-fact')].map(f => {
        const label = f.querySelector('.meta-label').getBoundingClientRect().left;
        const walk = document.createTreeWalker(f.querySelector('.meta-value'), NodeFilter.SHOW_TEXT,
            {acceptNode: n => n.textContent.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT});
        const range = document.createRange();
        range.selectNodeContents(walk.nextNode());
        const text = [...range.getClientRects()].filter(r => r.width > 0)[0];
        return [f.querySelector('.meta-label').innerText, Math.round(text.left - label)];
    })""")
    assert all(abs(dx) <= 1 for _, dx in offsets), offsets
