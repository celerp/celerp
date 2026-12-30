# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""System Recovery with real backups, including safety copy failures and the
pages still watching the session when recovery signs everyone out."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import tarfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import psycopg2
import pytest

from test_helpers import released_migration_history
from ui.i18n import t

from .conftest import answer_confirms, release_held_routes

pytestmark = pytest.mark.browser

_WAIT_MS = 30_000
_RENAMED = "Renamed After The Backup"


def _company_names(url: str) -> list[str]:
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM companies ORDER BY name")
        return [row[0] for row in cur.fetchall()]


_SIGNED_IN_DURING_RECOVERY = "signed-in-during-recovery"


def _sign_in_during_recovery(url: str, email: str) -> None:
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO session_registry (jti, user_id, company_id, expiry) "
                    "SELECT %s, uc.user_id, uc.company_id, now() + interval '1 hour' "
                    "FROM user_companies uc JOIN users u ON u.id = uc.user_id WHERE u.email = %s LIMIT 1",
                    (_SIGNED_IN_DURING_RECOVERY, email))
        assert cur.rowcount == 1


def _session_live(url: str, jti: str) -> bool:
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM session_registry WHERE jti = %s", (jti,))
        return cur.fetchone() is not None


def _rename_companies(url: str, name: str) -> None:
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("UPDATE companies SET name = %s", (name,))


def _archive(path, dump: bytes) -> str:
    from celerp.migrations.compatibility import running_version
    from celerp.services.backup_export import _pg_version
    meta = {"celerp_version": running_version(), "pg_version": _pg_version(),
            "enabled_modules": ["celerp-inventory"]}
    with tarfile.open(path, "w:gz") as tar:
        for name, body in (("database.dump", dump), ("meta.json", json.dumps(meta).encode()),
                           ("attachments/new.pdf", b"NEW")):
            info = tarfile.TarInfo(name=name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return str(path)


@pytest.fixture
def recovery(page, ui_server, tmp_path, monkeypatch):
    """A real dump of this database taken before its companies are renamed, on an
    installation that cannot make a safety copy. Yields (dump, names before, url)."""
    import celerp.config as config
    import celerp.routers.system as system
    from celerp.config import settings
    from celerp.services import backup, backup_export, session_tracker

    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    names = _company_names(url)
    with released_migration_history(settings.database_url):
        backup.dump_database(settings.database_url, tmp_path / "database.dump")
    dump = (tmp_path / "database.dump").read_bytes()
    _rename_companies(url, _RENAMED)

    async def _no_export(**_):
        raise RuntimeError("No space left on device")

    async def _keep_sessions(session):
        await session.commit()

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "backup_encryption_key", None)
    monkeypatch.setattr(backup_export, "export_full", _no_export)
    # The browser suite shares one signed-in session, which the restore would end.
    monkeypatch.setattr(session_tracker, "end_all_sessions", _keep_sessions)
    monkeypatch.setattr(config, "replace_enabled_modules", lambda names: False)
    monkeypatch.setattr(system, "_send_sigterm", lambda: None)
    (tmp_path / "data").mkdir()
    page.goto(f"{ui_server}/settings/system-recovery", wait_until="domcontentloaded")
    try:
        yield dump, names, url
    finally:
        with psycopg2.connect(url) as conn, conn.cursor() as cur:
            for name in names:
                cur.execute("UPDATE companies SET name = %s WHERE name = %s", (name, _RENAMED))


def test_system_recovery_safety_failure_confirm_browser(page, recovery, tmp_path):
    dump, names, url = recovery
    answer_confirms(page)
    page.set_input_files("#backup-import-input", _archive(tmp_path / "whole.celerp-backup", dump))
    button = page.locator('button:has-text("Restore without safety copy")')
    button.wait_for(timeout=_WAIT_MS)
    flash = page.locator("#backup-flash").inner_text()
    assert t("system_recovery.safety_failed", "en", detail="No space left on device") in flash
    assert "Nothing has been changed" in flash
    assert set(_company_names(url)) == {_RENAMED}
    assert not (tmp_path / "data" / "static" / "attachments").exists()

    button.click()
    page.wait_for_selector('#backup-flash:has-text("Database restored from the recovery point.")',
                           timeout=_WAIT_MS)
    assert _company_names(url) == names
    assert (tmp_path / "data" / "static" / "attachments" / "new.pdf").read_bytes() == b"NEW"


def test_system_recovery_refuses_a_cut_short_dump_browser(page, recovery, tmp_path):
    dump, names, url = recovery
    answer_confirms(page)
    page.set_input_files("#backup-import-input", _archive(tmp_path / "cut.celerp-backup", dump[:len(dump) // 8]))
    page.wait_for_selector("#backup-flash.flash--error", timeout=_WAIT_MS)
    flash = page.locator("#backup-flash").inner_text()
    assert "couldn't be restored" in flash and "pg_restore" in flash
    assert page.locator('button:has-text("Restore without safety copy")').count() == 0
    assert set(_company_names(url)) == {_RENAMED}
    assert not (tmp_path / "data" / "static" / "attachments").exists()


def _slow_answer(question: str) -> bool:
    """Confirms like a person reading the warning first."""
    time.sleep(6)
    return True


def test_import_backup_opens_the_file_picker_after_a_slow_confirm_browser(page, recovery, tmp_path):
    """Reading the warning for more than a few seconds must not stop the file picker
    from opening: the browser only lets a click open it for a short time."""
    dump, names, url = recovery
    answer_confirms(page, _slow_answer)
    with page.expect_file_chooser(timeout=_WAIT_MS) as chooser:
        page.click("#backup-import-btn")
    chooser.value.set_files(_archive(tmp_path / "whole.celerp-backup", dump))
    page.locator('button:has-text("Restore without safety copy")').wait_for(timeout=_WAIT_MS)


def test_import_backup_cancelled_at_the_warning_sends_nothing_browser(page, recovery, tmp_path):
    dump, names, url = recovery
    sent = []
    page.on("request", lambda r: sent.append(r.url) if "/backup/import" in r.url else None)
    answer_confirms(page, lambda question: False)
    with page.expect_file_chooser(timeout=_WAIT_MS) as chooser:
        page.click("#backup-import-btn")
    chooser.value.set_files(_archive(tmp_path / "whole.celerp-backup", dump))
    page.wait_for_timeout(1000)
    assert sent == []
    button = page.locator("#backup-import-btn")
    assert button.is_enabled() and button.inner_text() == t("btn.import_backup", "en")
    assert set(_company_names(url)) == {_RENAMED}


@pytest.fixture
def recorded_history():
    """The live database with its migration history recorded, as every install has it, so
    the safety copy a recovery takes of it can be put back."""
    from celerp.config import settings
    with released_migration_history(settings.database_url):
        yield


_TICK_SECONDS = 0.05
_RECOVERY_PAGE = "/settings/system-recovery"


def _wait_until(page, ready, timeout_ms):
    # Keep servicing Playwright's route handlers and confirmation binding while
    # the API thread works.
    deadline = time.monotonic() + timeout_ms / 1000
    while not ready() and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    return ready()


@pytest.fixture
def open_watched_page(ui_server, monkeypatch):
    """Wait for the API subscription. The UI proxy sends a keepalive even
    before it connects, so the browser's EventSource open is too early."""
    from celerp.routers import events

    monkeypatch.setattr(events, "_STREAM_TICK_SECONDS", _TICK_SECONDS)
    subscribe = events.subscribe
    subscribed = threading.Event()

    def _subscribe(company_id, user_id):
        queue = subscribe(company_id, user_id)
        subscribed.set()
        return queue

    def _open(page):
        subscribed.clear()
        page.goto(f"{ui_server}{_RECOVERY_PAGE}", wait_until="load")
        assert _wait_until(page, subscribed.is_set, 5000), "the page never subscribed to the API event stream"

    monkeypatch.setattr(events, "subscribe", _subscribe)
    return _open


@pytest.fixture
def live_dump(page, keep_sign_ins, recorded_history, tmp_path, monkeypatch):
    """Both the upload and its safety copy have migration history. Unlike
    'recovery', let the replacement really end the browser's session."""
    import celerp.config as config
    import celerp.routers.system as system
    from celerp.config import settings
    from celerp.services import backup

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    settings.data_dir.mkdir()
    monkeypatch.setattr(settings, "backup_encryption_key", None)
    monkeypatch.setattr(config, "replace_enabled_modules", lambda names: False)
    monkeypatch.setattr(system, "_send_sigterm", lambda: None)
    backup.dump_database(settings.database_url, tmp_path / "database.dump")
    answer_confirms(page)
    return (tmp_path / "database.dump").read_bytes()


@pytest.fixture
def live_archive(live_dump, tmp_path):
    return _archive(tmp_path / "whole.celerp-backup", live_dump)


@contextmanager
def _during_replacement(page, monkeypatch, path, start, *, put_back=False):
    """Hold the API after real session rotation, before it clears the marker.
    Also wait for the commit on a red test: losing the page doesn't stop it."""
    from celerp.services import backup_import

    started, entered = threading.Event(), threading.Event()
    release, finished = threading.Event(), threading.Event()
    replace = backup_import._replace_installation
    action = "continue_recovery" if path == "/backup/import/continue" else "run_recovery"
    run = getattr(backup_import, action)
    outcomes = []

    async def _replace(prepared):
        result = await replace(prepared)
        entered.set()
        await asyncio.to_thread(release.wait, _WAIT_MS / 1000)
        return result

    async def _run(*args, **kwargs):
        started.set()
        try:
            result = await run(*args, **kwargs)
            outcomes.append(result)
            return result
        finally:
            finished.set()

    monkeypatch.setattr(backup_import, "_replace_installation", _replace)
    monkeypatch.setattr(backup_import, action, _run)
    try:
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(path)):
            start()
        assert _wait_until(page, lambda: entered.is_set() or finished.is_set(), _WAIT_MS)
        assert entered.is_set() and backup_import.recovery_incomplete(), outcomes
        page.wait_for_timeout(8 * _TICK_SECONDS * 1000)
        assert backup_import.recovery_incomplete()
        yield
    finally:
        release.set()
        if started.is_set():
            assert _wait_until(page, finished.is_set, _WAIT_MS)
            assert not backup_import.recovery_incomplete(), outcomes
            # Even if the browser left, establish which answer it lost.
            result, = outcomes
            if put_back:
                assert not result.ok and "The installation was put back" in result.error, result
            else:
                assert result.ok, result.error


def _no_crash_warning(page):
    text = page.locator("body").inner_text()
    assert "System Recovery did not finish" not in text
    assert "Restart Celerp to try the recovery again" not in text


def _result(page):
    _no_crash_warning(page)
    assert urlsplit(page.url).path == _RECOVERY_PAGE, page.url
    page.locator('#backup-flash a[href="/login"]').wait_for(timeout=5000)
    # A deferred eviction on the first poll after the marker clears would
    # still take the answer away before the person could read it.
    page.wait_for_timeout(5 * _TICK_SECONDS * 1000)
    assert urlsplit(page.url).path == _RECOVERY_PAGE, page.url
    return page.locator("#backup-flash").inner_text()


@contextmanager
def _pending_upload(page, open_watched_page, live_dump, tmp_path):
    """The person accepted, but the file hasn't reached the server. A real
    refusal will be the answer, so no database replacement can cause a redirect."""
    held, navigations = [], []
    glob = "**/backup/import"
    page.route(glob, lambda route: held.append(route))
    try:
        open_watched_page(page)
        page.on("request", lambda r: navigations.append(r.url) if r.is_navigation_request() else None)
        cut = _archive(tmp_path / "cut.celerp-backup", live_dump[:len(live_dump) // 8])
        page.set_input_files("#backup-import-input", cut)
        assert _wait_until(page, lambda: bool(held), 5000)
        yield
        assert navigations == []
        held.pop().continue_()
        flash = page.locator("#backup-flash.flash--error")
        flash.wait_for(timeout=_WAIT_MS)
        assert "couldn't be restored" in flash.inner_text()
        assert navigations == []
        _no_crash_warning(page)
    finally:
        release_held_routes(page, glob, held)


def test_drain_cannot_interrupt_an_upload_before_the_marker_browser(page, open_watched_page, live_dump, tmp_path):
    from celerp.services import runtime_state

    with _pending_upload(page, open_watched_page, live_dump, tmp_path):
        try:
            runtime_state._drain_cache_set({"draining": True})
            page.wait_for_timeout(8 * _TICK_SECONDS * 1000)
        finally:
            # Let the actual upload through DrainMiddleware once released.
            runtime_state._drain_cache_bust()


def test_late_topbar_redirect_cannot_interrupt_an_upload_browser(page, open_watched_page, live_dump, tmp_path):
    """A load-triggered HTMX request can return an auth redirect independently of SSE."""
    held = []
    glob = "**/topbar-company-switcher"
    page.route(glob, lambda route: held.append(route))
    try:
        with _pending_upload(page, open_watched_page, live_dump, tmp_path):
            assert _wait_until(page, lambda: bool(held), 5000)
            held.pop().fulfill(status=200, headers={"HX-Redirect": "/login?reason=expired"}, body="")
            page.wait_for_timeout(200)
    finally:
        release_held_routes(page, glob, held)


def test_cloud_restore_keeps_the_result_when_the_stream_ticks_browser(
        page, open_watched_page, live_archive, tmp_path, monkeypatch):
    from celerp.config import settings
    from celerp.services import backup, backup_repo
    from ui import api_client

    monkeypatch.setattr(settings, "backup_encryption_key", base64.b64encode(bytes(32)).decode())
    monkeypatch.setattr(api_client, "get_backup_status", AsyncMock(return_value={
        "gateway_token_set": True, "subscription_tier": "cloud", "subscription_status": "active", "enc_ok": True,
    }))
    monkeypatch.setattr(api_client, "list_backups", AsyncMock(return_value={"items": [{"id": "snap-1"}]}))
    monkeypatch.setattr(backup_repo, "run_snapshot", AsyncMock(return_value=backup.BackupResult(ok=True, size_bytes=1)))
    monkeypatch.setattr(backup_repo, "reassemble_snapshot", AsyncMock(return_value=Path(live_archive)))
    open_watched_page(page)
    path = "/backup/restore/snap-1"
    restore = page.locator(f'button[hx-post="{path}"]')
    with _during_replacement(page, monkeypatch, path, restore.click):
        _no_crash_warning(page)
        assert urlsplit(page.url).path == _RECOVERY_PAGE, page.url
    flash = _result(page)
    assert t("system_recovery.restored", "en") in flash
    assert t("system_recovery.signed_out", "en") in flash
    safety, = (tmp_path / "data" / "recovery-safety").glob("pre-recovery-*.celerp-backup")
    assert t("system_recovery.safety_saved", "en", path=str(safety)) in flash


def test_continue_without_safety_keeps_the_result_when_the_stream_ticks_browser(
        page, open_watched_page, live_archive, monkeypatch):
    from celerp.services import backup_export

    monkeypatch.setattr(backup_export, "export_full", AsyncMock(side_effect=RuntimeError("No space left on device")))
    open_watched_page(page)
    page.set_input_files("#backup-import-input", live_archive)
    button = page.locator('button:has-text("Restore without safety copy")')
    button.wait_for(timeout=_WAIT_MS)
    with _during_replacement(page, monkeypatch, "/backup/import/continue", button.click):
        _no_crash_warning(page)
        assert urlsplit(page.url).path == _RECOVERY_PAGE, page.url
    flash = _result(page)
    assert t("system_recovery.restored", "en") in flash
    assert t("system_recovery.signed_out", "en") in flash


def test_failed_import_keeps_the_put_back_result_when_the_stream_ticks_browser(
        page, open_watched_page, live_archive, monkeypatch):
    from celerp.services import backup_import

    reconcile = backup_import._reconcile_schema
    failed = False

    async def _fail_once():
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("DuplicateColumn: column already exists")
        await reconcile()

    monkeypatch.setattr(backup_import, "_reconcile_schema", _fail_once)
    open_watched_page(page)
    with _during_replacement(page, monkeypatch, "/backup/import",
                             lambda: page.set_input_files("#backup-import-input", live_archive), put_back=True):
        _no_crash_warning(page)
        assert urlsplit(page.url).path == _RECOVERY_PAGE, page.url
    flash = _result(page)
    assert "System Recovery did not complete" in flash and "DuplicateColumn" in flash
    assert "The installation was put back" in flash
    assert t("system_recovery.failed_signed_out", "en") in flash


def test_other_open_tab_reaches_sign_in_after_import_browser(
        page, open_watched_page, live_archive, monkeypatch):
    """Only the tab posting the file owns the result, even on the same URL."""
    open_watched_page(page)
    other = page.context.new_page()
    try:
        open_watched_page(other)
        with _during_replacement(page, monkeypatch, "/backup/import",
                                 lambda: page.set_input_files("#backup-import-input", live_archive)):
            _no_crash_warning(other)
        other.wait_for_selector("#email", timeout=5000)
        assert urlsplit(other.url).path == "/login"
        _no_crash_warning(other)
        flash = _result(page)
        assert t("system_recovery.imported", "en") in flash
        assert t("system_recovery.signed_out", "en") in flash
    finally:
        other.close()


def test_login_opened_during_import_recovers_without_retry_browser(
        page, ui_server, unauthed_page, open_watched_page, live_archive, monkeypatch):
    """A fresh visitor has no old stream to deliver the end of recovery."""
    open_watched_page(page)
    unauthed_page.context.clear_cookies()
    with _during_replacement(page, monkeypatch, "/backup/import",
                             lambda: page.set_input_files("#backup-import-input", live_archive)):
        unauthed_page.goto(f"{ui_server}/login", wait_until="domcontentloaded")
        _no_crash_warning(unauthed_page)
        assert not unauthed_page.locator("#email").is_visible()
    unauthed_page.wait_for_selector("#email", timeout=5000)
    _no_crash_warning(unauthed_page)


def test_signing_in_elsewhere_still_sends_the_idle_recovery_page_to_login_browser(
        page, api_server, seeded_user, keep_sign_ins, open_watched_page, monkeypatch):
    from celerp.gateway import state

    monkeypatch.setattr(state, "get_session_token", lambda: "")
    open_watched_page(page)
    login = {"email": seeded_user["email"], "password": seeded_user["password"]}
    r = httpx.post(f"{api_server}/auth/login-force", json=login, timeout=10)
    assert r.status_code == 200, r.text
    page.wait_for_selector("#email", timeout=5000)
    assert urlsplit(page.url).path == "/login" and "reason=evicted" in page.url


def test_deploy_drain_still_sends_the_idle_recovery_page_to_login_browser(page, open_watched_page):
    """Drain leaves the nonce valid. Observe the navigation itself, before
    /login can recognise the still-valid cookies and redirect back into the app."""
    from celerp.services import runtime_state

    open_watched_page(page)
    try:
        with page.expect_request(lambda r: r.is_navigation_request() and r.url.endswith("/login?reason=expired"),
                                 timeout=5000):
            runtime_state._drain_cache_set({"draining": True})
    finally:
        runtime_state._drain_cache_bust()


def test_failed_recovery_shows_its_outcome_after_signing_in_again_browser(
        page, ui_server, seeded_user, keep_sign_ins, recorded_history, tmp_path, monkeypatch):
    """A recovery that fails after it started is put back and signs everyone out. The page
    says so and offers sign-in; the login page says only that it did not complete; the
    first page after signing in again shows the failure, once."""
    import celerp.config as config
    import celerp.routers.system as system
    from celerp.config import settings
    from celerp.services import backup, backup_import

    from .conftest import clear_session_registry

    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    names = _company_names(url)
    backup.dump_database(settings.database_url, tmp_path / "database.dump")
    dump = (tmp_path / "database.dump").read_bytes()
    real_reconcile = backup_import._reconcile_schema
    failed = []

    async def _reconcile_fails_once():
        if not failed:
            failed.append(True)
            raise RuntimeError("DuplicateColumn: column already exists")
        await real_reconcile()
        # Someone signs in while the installation is being put back; the recovery still
        # ends that session. Without this the sign-out only finds a session when a request
        # happens to land in that window.
        _sign_in_during_recovery(url, seeded_user["email"])

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "backup_encryption_key", None)
    monkeypatch.setattr(backup_import, "_reconcile_schema", _reconcile_fails_once)
    monkeypatch.setattr(config, "replace_enabled_modules", lambda names: False)
    monkeypatch.setattr(system, "_send_sigterm", lambda: None)
    (tmp_path / "data").mkdir()
    # The safety copy is checked like any backup: it needs the history every install has.
    with released_migration_history(settings.database_url):
        page.goto(f"{ui_server}/settings/system-recovery", wait_until="domcontentloaded")
        answer_confirms(page)
        page.set_input_files("#backup-import-input", _archive(tmp_path / "whole.celerp-backup", dump))
        page.wait_for_selector("#backup-flash .flash--error", timeout=_WAIT_MS)
        flash = page.locator("#backup-flash").inner_text()
        assert "System Recovery did not complete" in flash and "DuplicateColumn" in flash
        assert t("system_recovery.failed_signed_out", "en") in flash
        assert _company_names(url) == names
        assert not _session_live(url, _SIGNED_IN_DURING_RECOVERY)

        page.click('#backup-flash a:has-text("Sign in")')
        page.wait_for_selector("#email", timeout=_WAIT_MS)
        assert t("auth.recovery_failed_signin", "en") in page.content()
        assert "DuplicateColumn" not in page.content()

        clear_session_registry()
        page.fill("#email", seeded_user["email"])
        page.fill("#password", seeded_user["password"])
        page.click('button[type="submit"]')
        page.wait_for_selector("#main-content", timeout=_WAIT_MS)
        outcome = page.locator("#main-content .flash--error").first
        outcome.wait_for(timeout=_WAIT_MS)
        assert "System Recovery did not complete" in outcome.inner_text()
        assert "DuplicateColumn" in outcome.inner_text()

        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#main-content", timeout=_WAIT_MS)
        assert "did not complete" not in page.locator("#main-content").inner_text()
