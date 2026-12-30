# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""While a System Recovery is unfinished only the anonymous liveness probes
answer. Every other route, including both readiness probes, the authenticated
host health page and the other internal probes, is refused before it runs: the
installation does not report itself ready, and no session from before the
recovery is checked against a half-restored database."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup

from celerp.services import backup_import
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio


@pytest.fixture
def unfinished_recovery(tmp_path, monkeypatch):
    from celerp.config import settings
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    (tmp_path / backup_import.RECOVERY_MARKER).write_text("{}")
    assert backup_import.recovery_incomplete()


@pytest.mark.parametrize("path", ["/health", "/__celerp/health"])
async def test_liveness_probe_answers_during_unfinished_recovery(client, unfinished_recovery, path):
    r = await client.get(path)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"


async def test_login_after_a_crash_still_says_to_restart(client, auth, unfinished_recovery):
    """Only the marker survived. Nobody in this process is finishing the recovery."""
    import html
    from test_helpers import ui_signed_in

    async with ui_signed_in(auth["headers"]["Authorization"].removeprefix("Bearer ")) as ui:
        r = await ui.get("/login?reason=evicted")
    body = html.unescape(r.text)
    assert t("error.recovery_incomplete", "en") in body
    assert "System Recovery did not finish" in body and "Restart Celerp" in body


_LOGIN = {"email": "owner@example.com", "password": "owner-password", "next": "/docs?page=2&status=open"}


@pytest.fixture
async def login_ui(client, monkeypatch):
    """Sign-in and bootstrap checks go to the same installation without a session."""
    from celerp.main import app
    from ui import api_client
    from ui.app import app as ui_app

    monkeypatch.setattr(api_client, "_get_transport", lambda: httpx.ASGITransport(app=app))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://ui") as ui:
        yield ui


def _waiting_link(response):
    from ui.routes.auth import _AWAIT_RECOVERY_JS

    assert response.status_code == 503
    page = BeautifulSoup(response.text, "html.parser")
    assert t("error.recovery_running", "en") in page.get_text()
    assert page.select_one("#email") is None
    assert _AWAIT_RECOVERY_JS.strip() in response.text
    return urlsplit(page.select_one("a#await-recovery")["href"])


async def _login_while_replacing(ui, path):
    from celerp.services import backup_state

    with backup_state.writes_paused():
        assert backup_import.recovery_running()
        waiting = _waiting_link(await ui.get("/login"))
        retry = _waiting_link(await ui.post(path, data=_LOGIN))
    assert retry.path == waiting.path == "/login"
    assert parse_qs(retry.query)["next"] == [_LOGIN["next"]]


async def test_login_waits_for_recovery_and_keeps_next(login_ui, unfinished_recovery):
    await _login_while_replacing(login_ui, "/login")


async def test_force_login_waits_for_recovery_and_keeps_next(login_ui, unfinished_recovery):
    await _login_while_replacing(login_ui, "/login-force")


@pytest.mark.parametrize("path", ["/login", "/login-force"], ids=["login", "login-force"])
async def test_interrupted_recovery_leaves_the_refusal_and_email_on_the_form(login_ui, unfinished_recovery, path):
    assert not backup_import.recovery_running()
    response = await login_ui.post(path, data=_LOGIN)
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("#await-recovery") is None
    form = page.select_one('form[action="/login"]')
    assert t("error.recovery_incomplete", "en") in form.get_text()
    assert form.select_one("#email")["value"] == _LOGIN["email"]
    assert form.select_one('input[name="next"]')["value"] == _LOGIN["next"]


@pytest.mark.parametrize("path", ["/health/ready", "/__celerp/ready", "/health/system", "/companies/me"])
async def test_readiness_and_other_routes_are_refused_before_they_run(client, unfinished_recovery, path):
    """Readiness stays 503 until recovery converges, and neither the session nor
    the database is touched to say so."""
    from celerp.db import get_session
    from celerp.main import app
    from celerp.services.auth import get_current_user

    calls = []

    async def _user():
        calls.append("auth")
        return None

    async def _session():
        calls.append("db")
        yield None

    saved = dict(app.dependency_overrides)
    app.dependency_overrides.update({get_current_user: _user, get_session: _session})
    try:
        r = await client.get(path, headers={"Authorization": "Bearer old-session"})
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
    assert r.status_code == 503, (path, r.text)
    assert refusal_text(r.json()["detail"]) == t("error.recovery_incomplete", "en")
    assert calls == []


@pytest.mark.parametrize("path", [
    "/__celerp/drain", "/__celerp/", "/__celerp/anything", "/health/system", "/health/other",
    "/health/ready/", "/healthz", "/health/../companies/me",
])
async def test_other_probe_paths_are_refused_during_unfinished_recovery(client, unfinished_recovery, path):
    r = await client.get(path)
    assert r.status_code == 503, (path, r.text)


async def test_probes_and_routes_answer_normally_without_a_recovery_marker(client, tmp_path, monkeypatch):
    from celerp.config import settings
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    for path in ("/health/ready", "/__celerp/ready"):
        r = await client.get(path)
        assert r.status_code == 200 and r.json() == {"status": "ok", "db": "ok"}, (path, r.text)
    assert (await client.get("/__celerp/drain")).status_code == 200
    assert (await client.get("/health/system")).status_code == 401
