# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Pages opened while a System Recovery runs say so and go on by themselves when it ends."""
import asyncio
import html

import httpx
import pytest

from ui.i18n import t
from celerp.services import backup_import, backup_state
from test_helpers import ui_signed_in


@pytest.fixture
def running_recovery(tmp_path, monkeypatch):
    from celerp.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with backup_state.writes_paused():
        backup_import._mark_recovery_started(tmp_path / "safety.celerp-backup", [], [])
        yield
        backup_import._mark_recovery_finished()


def _token(auth):
    return auth["headers"]["Authorization"].removeprefix("Bearer ")


async def test_the_sign_in_page_waits_for_the_recovery(client, auth, running_recovery):
    async with ui_signed_in(_token(auth)) as ui:
        r = await ui.get("/login")
    # 503 until the recovery ends is what the page's own check waits on.
    assert r.status_code == 503
    body = html.unescape(r.text)
    assert t("error.recovery_running", "en") in body
    assert t("error.recovery_incomplete", "en") not in body
    assert 'id="await-recovery"' in r.text


async def test_a_page_of_the_app_names_the_running_recovery(client, auth, running_recovery):
    """It keeps the event stream that takes it to sign-in when the recovery ends."""
    async with ui_signed_in(_token(auth)) as ui:
        r = await ui.get("/settings/system-recovery")
    body = html.unescape(r.text)
    assert t("error.recovery_incomplete", "en") not in body
    assert "/events/stream" in r.text


@pytest.mark.parametrize("page", ["/docs/doc:1", "/inventory/item:1"])
async def test_a_record_opened_during_a_recovery_names_it(client, auth, running_recovery, page):
    from ui.app import app as ui_app

    # An unhandled error is answered with 500, as in a browser.
    answers = httpx.ASGITransport(app=ui_app, raise_app_exceptions=False)
    async with ui_signed_in(_token(auth)) as ui, httpx.AsyncClient(
            transport=answers, base_url="http://ui", cookies=ui.cookies) as browser:
        r = await browser.get(page)
    assert r.status_code == 503
    assert t("error.recovery_running", "en") in html.unescape(r.text)


async def test_a_reopened_stream_of_an_ended_session_goes_to_sign_in(monkeypatch):
    """A tab whose stream broke while the database was replaced opens it again afterwards."""
    from fasthtml.common import FastHTML

    from test_helpers import make_test_token
    from ui.routes import events

    async def api(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 401 Unauthorized\r\ncontent-length: 2\r\nconnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(api, "127.0.0.1", 0)
    monkeypatch.setattr("ui.config.API_BASE", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    app = FastHTML()
    events.setup_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ui",
                                     cookies={"celerp_token": make_test_token()}) as ui:
            r = await asyncio.wait_for(ui.get("/events/stream"), 10)
    finally:
        server.close()
        await server.wait_closed()
    assert "event: evicted\ndata: {}\n\n" in r.text
