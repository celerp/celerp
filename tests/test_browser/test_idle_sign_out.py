# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The idle sign-out ends the session of every tab, so it waits until no tab is being used."""
from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.browser

IDLE_SECONDS = 4


def test_work_in_one_tab_keeps_an_untouched_tab_signed_in(page, browser_context, ui_server, monkeypatch):
    monkeypatch.setattr("celerp.config.effective_idle_logout_minutes", lambda: IDLE_SECONDS / 60)
    sign_outs: list[str] = []

    def signed_out(route):
        # The suite shares one session, so the sign-out is recorded and not carried out.
        sign_outs.append(route.request.url)
        route.fulfill(body="signed out")

    browser_context.route("**/logout?*", signed_out)
    other = browser_context.new_page()
    try:
        other.goto(f"{ui_server}/settings/general", wait_until="domcontentloaded")
        page.goto(f"{ui_server}/settings/general", wait_until="domcontentloaded")
        until = time.monotonic() + IDLE_SECONDS * 2
        x = 100
        while time.monotonic() < until:
            x += 1
            page.mouse.move(x, 200)
            page.wait_for_timeout(250)
        assert sign_outs == [], "an untouched tab signed out the person working in another"
        page.wait_for_url("**/logout?reason=idle*", timeout=IDLE_SECONDS * 3000)
    finally:
        other.close()
        browser_context.unroute("**/logout?*", signed_out)
