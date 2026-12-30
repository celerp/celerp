# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Browser test: under prefers-reduced-motion the document More menu opens without its drop-in
animation, and the section and sidebar chevrons turn without a transition."""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser


def test_reduced_motion_stills_more_menu_and_chevrons(page, ui_server, api):
    line = {"name": "A", "quantity": 1, "unit_price": 10.0, "line_total": 10.0,
            "sku": f"RM-{uuid.uuid4().hex[:6]}"}
    r = api.post("/docs", json={"doc_type": "invoice", "status": "draft", "line_items": [line]})
    assert r.status_code in {200, 201}, r.text
    doc_id = r.json()["id"]
    assert api.post(f"/docs/{doc_id}/finalize").status_code in {200, 201}

    page.emulate_media(reduced_motion="reduce")
    try:
        page.goto(f"{ui_server}/docs/{doc_id}", wait_until="domcontentloaded")
        page.locator("h1.page-title").wait_for(timeout=10000)
        more = page.locator(".doc-actions-left .doc-more")
        more.locator(":scope > summary").click()
        menu = more.locator(":scope > .doc-more-menu")
        menu.wait_for(state="visible")

        assert menu.evaluate("m => getComputedStyle(m).animationName") == "none"
        chevron = page.locator(".section-chevron").first
        assert chevron.evaluate("e => getComputedStyle(e).transitionDuration") == "0s"
        arrow = page.locator(".sidebar-group-arrow").first
        assert arrow.evaluate("e => getComputedStyle(e).transitionDuration") == "0s"
    finally:
        page.emulate_media(reduced_motion="no-preference")
