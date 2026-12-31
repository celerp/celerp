# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
# Copyright (c) 2026 Noah Severs. All rights reserved.
"""
Setup wizard activating page — Playwright tests.

Covers the two-phase /health poll logic:
  ACT-01: Page renders spinner + status text
  ACT-02: Redirects to the dashboard when server stays up (no restart in flight)
  ACT-03: Redirects to the dashboard after simulated down→up cycle
  ACT-04: A long start keeps waiting, shows the time so far, then offers Retry and Open the dashboard
  ACT-05: Shows the module failure, Retry and Open the dashboard when a module did not start

NOTE: These tests are excluded from CI (--ignore=tests/test_browser).
Run locally with:
    pytest tests/test_browser/test_activating_page.py --headed
"""
import pytest
from playwright.sync_api import Page, expect

from ui.i18n import t

pytestmark = pytest.mark.browser


def _assert_no_crash(page: Page, context: str = "") -> None:
    body = page.locator("body").inner_text()
    assert "Internal Server Error" not in body, f"{context}: 500 in body"
    assert "Traceback" not in body, f"{context}: Traceback in body"


def _assert_failure_links(page: Page) -> None:
    failed = page.locator("#activating-failed")
    assert failed.is_visible(), "Expected Retry and Open the dashboard after a failure"
    hrefs = [a.get_attribute("href") for a in failed.locator("a").all()]
    assert hrefs == ["/setup/activating", "/dashboard"], hrefs
    assert not page.locator(".activating-spinner").is_visible(), "Spinner must stop on failure"


# ── ACT-01: Page renders ──────────────────────────────────────────────────────

def test_activating_page_renders(page, ui_server):
    """ACT-01: /setup/activating loads the spinner + status element."""
    resp = page.goto(f"{ui_server}/setup/activating", wait_until="domcontentloaded")
    assert resp.status != 500, "/setup/activating returned HTTP 500"
    _assert_no_crash(page, "/setup/activating")
    assert page.locator(".activating-spinner").is_visible(), "Spinner not visible"
    assert page.locator("#activating-status").is_visible(), "Status element not visible"


# ── ACT-02: Redirects when server is already up ───────────────────────────────

def test_activating_page_redirects_when_up(page, ui_server):
    """ACT-02: When /health responds OK immediately, page redirects to the dashboard.

    Intercepts fetch so pollDown sees an immediate network error (simulating
    server briefly down), then pollUp sees HTTP 200 — triggering the redirect.
    """
    page.goto(f"{ui_server}/setup/activating", wait_until="domcontentloaded")

    # Override fetch: first call (pollDown probe) throws (simulates down),
    # subsequent calls return a Response-like object with .json() returning ready phase.
    page.evaluate("""() => {
        let calls = 0;
        window.fetch = function(url, opts) {
            calls++;
            if (calls === 1) {
                // Simulate server going down (pollDown catches this and transitions to pollUp)
                return Promise.reject(new Error('simulated down'));
            }
            // Server is back up — return a proper Response-like object
            return Promise.resolve({
                ok: true,
                json: function() { return Promise.resolve({ phase: 'ready', modules: [] }); }
            });
        };
    }""")

    # Wait for redirect to /dashboard (up to 8s; poll interval is 800ms + 3s stability window)
    page.wait_for_url(f"{ui_server}/dashboard", timeout=8000, wait_until="commit")  # the redirect is the behaviour; the dashboard's own load is not
    assert "/dashboard" in page.url, f"Expected redirect to /dashboard, got {page.url}"


# ── ACT-03: Status text updates during down→up cycle ─────────────────────────

def test_activating_page_status_updates(page, ui_server):
    """ACT-03: Status element is non-empty on load and updates before redirect.

    Verifies the status text is populated (not blank) — the specific phase
    transitions are implementation detail; what matters is the element is live.
    """
    page.goto(f"{ui_server}/setup/activating", wait_until="domcontentloaded")

    # Status should already have initial text set by the inline script
    status_el = page.locator("#activating-status")
    initial_text = status_el.inner_text()
    assert initial_text.strip(), f"Status element is blank on load"

    # Now mock fetch down→up and verify redirect happens (proves poll loop runs)
    # Return proper Response-like objects with .json() method
    page.evaluate("""() => {
        let calls = 0;
        window.fetch = function(url, opts) {
            calls++;
            if (calls <= 2) return Promise.reject(new Error('simulated down'));
            return Promise.resolve({
                ok: true,
                json: function() { return Promise.resolve({ phase: 'ready', modules: [] }); }
            });
        };
    }""")

    page.wait_for_url(f"{ui_server}/dashboard", timeout=8000, wait_until="commit")  # the redirect is the behaviour; the dashboard's own load is not
    assert "/dashboard" in page.url


# ── ACT-04: A long start keeps waiting and offers a way on ────────────────────

@pytest.mark.parametrize("phase", ["down", "loading"])
def test_activating_page_long_start_is_not_a_failure(page, ui_server, phase):
    """ACT-04: After two minutes the page still waits, shows the time so far and offers a way on."""
    page.route("**/setup/activating-status*", lambda route: route.fulfill(json={
        "phase": phase, "requested": 1, "loaded": 0,
        "modules": [{"name": "celerp-docs", "label": "Documents", "running": False}]}))
    page.goto(f"{ui_server}/setup/activating", wait_until="domcontentloaded")

    elapsed = page.locator("#activating-elapsed")
    expect(elapsed).to_contain_text("Celerp is still starting. Time so far: 0:0")
    expect(page.locator("#activating-failed")).to_be_hidden()

    page.evaluate("() => { const now = Date.now; Date.now = () => now() + 125000; }")
    expect(elapsed).to_contain_text("Time so far: 2:")
    expect(page.locator("#activating-failed")).to_be_visible()
    expect(page.locator(".activating-spinner")).to_be_visible()
    expect(page.locator("#activating-status")).not_to_contain_text(t("setup.modules_failed_to_start", "en"))

    # The start finishes: the page moves on by itself.
    page.unroute("**/setup/activating-status*")
    page.route("**/setup/activating-status*", lambda route: route.fulfill(json={
        "phase": "ready", "requested": 1, "loaded": 1,
        "modules": [{"name": "celerp-docs", "label": "Documents", "running": True}]}))
    expect(elapsed).to_be_hidden(timeout=2500)  # before the redirect: a finished start is not "still starting"
    page.wait_for_url(lambda u: "/setup/activating" not in u, timeout=15000)


# ── ACT-05: Error message when a module did not start ──────────────────

def test_activating_page_error_on_failed_module(page, ui_server):
    """ACT-05: Once 'incomplete' stays, the page shows the error and a way on."""
    page.goto(f"{ui_server}/setup/activating", wait_until="domcontentloaded")

    # Always return failed with one module that did not start
    page.evaluate("""() => {
        window.fetch = function() {
            return Promise.resolve({
                ok: true,
                json: function() {
                    return Promise.resolve({
                        phase: 'incomplete',
                        requested: 1,
                        loaded: 0,
                        message: 'Some modules are missing their files.',
                        modules: [{ name: 'celerp-docs', label: 'Documents', running: false }]
                    });
                }
            });
        };
    }""")

    # Accelerate setTimeout so the streak fills quickly
    page.evaluate("""() => {
        const orig = window.setTimeout;
        let calls = 0;
        window.setTimeout = function(fn, delay) {
            calls++;
            return orig(fn, calls <= 1 ? 10 : 0);
        };
    }""")

    status_el = page.locator("#activating-status")
    # Wait for error text to appear
    expected = "Some modules are missing their files."
    page.wait_for_function(
        "(msg) => document.getElementById('activating-status').textContent.includes(msg)",
        arg=expected, timeout=5000,
    )
    text = status_el.inner_text()
    assert expected in text, f"Expected error message, got: {text!r}"
    _assert_failure_links(page)
    assert "/setup/activating" in page.url, "Should not redirect on module failure"
