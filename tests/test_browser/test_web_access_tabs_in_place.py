# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-046: the Web Access tabs swap their panel in place, push the tab into the address, and
the page is not reloaded."""
import pytest

pytestmark = pytest.mark.browser

_HEADINGS = {"status": "Remote Access", "website": "Remote Access", "accounting": "Remote Access",
             "payments": "Online Payments"}


def test_tabs_swap_without_reloading_the_page(page, ui_server, monkeypatch):
    import celerp.gateway.state as gw_state
    import ui.routes.settings_cloud as sc

    async def _fake_relay_state(token):
        return ("connecting", "https://demo.celerp.com", "team", False, True, True, True)

    monkeypatch.setattr(sc, "_relay_state", _fake_relay_state)
    monkeypatch.setattr(gw_state, "get_commercial_mode", lambda: "celerp_direct")

    page.goto(f"{ui_server}/settings/cloud", wait_until="domcontentloaded")
    page.wait_for_selector(".settings-tabs a.tab")
    page.evaluate("window.__same_document = true")
    for key in ("website", "accounting", "payments", "status"):
        href = "/settings/payments" if key == "payments" else "/settings/cloud" + ("" if key == "status" else f"?tab={key}")
        link = page.locator(f'.settings-tabs a.tab[href="{href}"]') if key != "status" else page.locator(".settings-tabs a.tab").first
        link.click()
        page.wait_for_function("(k) => document.querySelector('.settings-tabs a.tab--active') && "
                               "document.querySelector('.settings-tabs a.tab--active').getAttribute('href').includes(k === 'status' ? 'cloud' : k)", arg=key)
        assert page.evaluate("window.__same_document") is True, f"{key} tab reloaded the page"
        assert page.locator("#cloud-tabbed .settings-tabs").count() == 1
        if key != "status":
            assert key in page.url or key == "payments" and "payments" in page.url
        # The heading names the page the tab opens, never the one it was switched from.
        assert page.locator("h1").count() == 1
        assert page.locator("h1").inner_text().strip() == _HEADINGS[key], key
    assert page.locator(".settings-tabs a.tab--active").count() == 1
    # Back returns to Payments, and its heading with it.
    page.go_back()
    page.wait_for_url("**/settings/payments")
    page.wait_for_function("(h) => (document.querySelector('h1') || {}).innerText === h", arg=_HEADINGS["payments"])
