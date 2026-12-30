# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The page that sent a System Recovery request is released again when no result can come,
and a tab that lost its event stream still finds the way to sign in."""
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from ui.i18n import t

from .conftest import answer_confirms, answer_in_app, htmx_settled, release_held_routes

pytestmark = pytest.mark.browser


def test_a_lost_connection_releases_the_page_browser(page, ui_server, tmp_path):
    archive = tmp_path / "any.celerp-backup"
    archive.write_bytes(b"x")
    held = []
    glob = "**/backup/import"
    page.route(glob, lambda route: held.append(route))
    try:
        page.goto(f"{ui_server}/settings/system-recovery", wait_until="load")
        answer_confirms(page)
        page.set_input_files("#backup-import-input", str(archive))
        page.wait_for_function("celerpPageKept()", timeout=5000)
        page.evaluate("celerpGo('/login'); celerpReload()")
        page.evaluate("""() => {
            celerpResume('resume-key', 'reloadWith', 'resume-marker');
            document.body.dispatchEvent(new CustomEvent('htmx:afterSettle', {bubbles: true}));
        }""")
        assert page.evaluate("sessionStorage.getItem('resume-marker')") is None
        button = page.locator("#backup-import-btn")
        assert button.inner_text() == t("auth.restoring", "en")
        held.pop().abort()
        page.wait_for_function("!celerpPageKept()", timeout=5000)
        assert button.inner_text() == t("btn.import_backup", "en")
        assert urlsplit(page.url).path == "/settings/system-recovery"
        page.evaluate("celerpGo('/settings/general')")
        page.wait_for_url("**/settings/general*", timeout=5000)
    finally:
        release_held_routes(page, glob, held)


@pytest.fixture
def restore_buttons(page, ui_server, monkeypatch):
    """The Restore buttons of two recovery points, and every recovery request sent, held."""
    from ui import api_client

    monkeypatch.setattr(api_client, "get_backup_status", AsyncMock(return_value={
        "gateway_token_set": True, "subscription_tier": "cloud", "subscription_status": "active", "enc_ok": True,
    }))
    monkeypatch.setattr(api_client, "list_backups", AsyncMock(return_value={"items": [{"id": "one"}, {"id": "two"}]}))
    held = []
    glob = "**/backup/restore/**"
    page.route(glob, lambda route: held.append(route))
    try:
        page.goto(f"{ui_server}/settings/system-recovery", wait_until="load")
        buttons = [page.locator(f'button[hx-post="/backup/restore/{point}"]') for point in ("one", "two")]
        htmx_settled(buttons[0])
        yield buttons, held
    finally:
        release_held_routes(page, glob, held)


def _start_first(page, buttons):
    buttons[0].click()
    assert answer_in_app(page, True) == t("system_recovery.confirm", "en")
    page.wait_for_function("celerpPageKept()", timeout=5000)


def test_a_second_recovery_says_why_it_is_not_sent_browser(page, restore_buttons):
    buttons, held = restore_buttons
    _start_first(page, buttons)
    buttons[1].click()
    answer_in_app(page, True)
    page.locator("#toast-container .toast--visible").get_by_text(
        t("error.recovery_running", "en"), exact=True).wait_for(timeout=5000)
    # Longer than a toast takes to leave once it is dismissed.
    page.wait_for_timeout(600)
    assert page.locator("#toast-container .toast--visible").count() == 1
    assert len(held) == 1


def test_pressing_restore_again_asks_nothing_more_browser(page, restore_buttons):
    buttons, held = restore_buttons
    _start_first(page, buttons)
    page.wait_for_function("!document.querySelector('dialog.confirm-dialog')", timeout=5000)
    # What a press does, whether or not the button still takes one.
    buttons[0].evaluate("b => b.click()")
    page.wait_for_timeout(300)
    assert page.locator("dialog.confirm-dialog").count() == 0
    held.pop().abort()
    page.wait_for_function("!celerpPageKept()", timeout=5000)
    page.wait_for_timeout(300)
    assert page.locator("dialog.confirm-dialog").count() == 0 and not held
    assert buttons[0].is_enabled()


def test_a_tab_with_a_refused_stream_and_no_session_reaches_sign_in_browser(page, ui_server, keep_sign_ins):
    page.route("**/events/stream", lambda r: r.fulfill(status=503, body=""))
    page.goto(f"{ui_server}/settings/system-recovery", wait_until="load")
    page.context.clear_cookies()
    page.wait_for_selector("#email", timeout=10000)
    assert urlsplit(page.url).path == "/login"
