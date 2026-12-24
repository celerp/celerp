# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test (GEN-067): a void document says who voided it and when, strikes its total and
offers no primary action; a type that never posts says so once in GL impact."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import open_tab
from .test_doc_header import _doc

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("doc_type", ["invoice", "bill", "credit_note", "memo"])
def test_a_void_document_names_who_voided_it(page, ui_server, api, doc_type):
    doc_id = _doc(api, doc_type, "void")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    callout = page.locator(".doc-void-callout")
    expect(callout).to_have_text(re.compile(r"^\s*Voided \d{4}-\d{2}-\d{2} \d{2}:\d{2} by .+"))
    # GEN-079: and why (the reason given when voiding).
    expect(callout.locator(".doc-void-reason")).to_have_text("Reason: test")
    key = page.locator(".doc-summary-fact--key .meta-value")
    assert key.evaluate("e => getComputedStyle(e).textDecorationLine") == "line-through"
    # GEN-101: the total is struck through too, and the notice is the neutral gray callout.
    total = page.locator(".doc-summary-strip .meta-value[data-mirror='doc-total']")
    assert total.evaluate("e => getComputedStyle(e).textDecorationLine") == "line-through"
    assert callout.evaluate("e => getComputedStyle(e).backgroundColor") != "rgb(239, 246, 255)"
    assert page.locator(".doc-actions-left > .btn--primary").count() == 0
    expect(page.locator("h1.page-title .status-chip")).to_have_class(re.compile("status-chip--gray"))


@pytest.mark.parametrize("doc_type", ["invoice", "credit_note"])
def test_a_void_document_offers_no_edit(page, ui_server, api, doc_type):
    """GEN-078: a void document's page is read-only (changed only after Unvoid): no cell opens an editor."""
    doc_id = _doc(api, doc_type, "void")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    assert page.locator(".doc-detail [hx-get*='/field/']").count() == 0
    assert page.locator(".doc-detail select[hx-patch]").count() == 0
    cell = page.locator(".doc-card-party .editable-cell").first
    assert cell.evaluate("e => getComputedStyle(e).cursor") == "default"


def test_a_quotation_says_once_that_it_never_posts(page, ui_server, api):
    doc_id = _doc(api, "quotation", "issued")
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    open_tab(page, "gl")
    expect(page.locator(".gl-impact-none")).to_have_count(1)
    expect(page.locator(".gl-impact-none")).to_have_text("This document does not affect the general ledger.")
