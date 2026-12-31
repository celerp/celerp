# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Issuing a draft takes a moment: its button is disabled from the click until the page answers,
so a second click sends nothing, and it can be pressed again when the issue was refused."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser


def test_the_issue_button_is_busy_while_it_works(page, ui_server, api):
    r = api.post("/docs", json={"doc_type": "invoice", "status": "draft", "currency": "USD",
                                "line_items": [{"name": "Service", "description": "Service", "quantity": 1, "unit_price": 10}]})
    assert r.status_code in (200, 201), r.text
    doc_id = r.json().get("id") or r.json().get("entity_id")
    held = []
    page.route("**/action/finalize", lambda route: held.append(route))
    page.goto(f"{ui_server}/docs/{doc_id}", wait_until="load")
    button = page.locator("button[onclick*='/action/finalize']")
    with page.expect_request("**/action/finalize"):
        button.click()
    page.wait_for_function("() => document.querySelector(\"button[onclick*='/action/finalize']\").disabled")
    button.click(force=True)
    page.wait_for_timeout(300)
    assert len(held) == 1
    held[0].fulfill(status=204, headers={"HX-Trigger": '{"celerpToast": {"message": "Refused", "type": "error"}}'})
    page.wait_for_function("() => !document.querySelector(\"button[onclick*='/action/finalize']\").disabled")
