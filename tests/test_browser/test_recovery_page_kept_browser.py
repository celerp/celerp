# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The page that sent a System Recovery request is released again when no result can come,
and a tab that lost its event stream still finds the way to sign in."""
from urllib.parse import urlsplit

import pytest

from ui.i18n import t

from .conftest import answer_confirms, release_held_routes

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


def test_a_tab_with_a_refused_stream_and_no_session_reaches_sign_in_browser(page, ui_server, keep_sign_ins):
    page.route("**/events/stream", lambda r: r.fulfill(status=503, body=""))
    page.goto(f"{ui_server}/settings/system-recovery", wait_until="load")
    page.context.clear_cookies()
    page.wait_for_selector("#email", timeout=10000)
    assert urlsplit(page.url).path == "/login"
