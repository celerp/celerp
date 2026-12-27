# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""First-admin setup-code guard for headless (network-exposed) installs."""

from __future__ import annotations

import errno
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from celerp.cli import _config_path, _read_config, _write_config, main
from celerp.config import read_config, write_config
from celerp.services.bootstrap import clear_setup_code


_REG = {"company_name": "C", "email": "a@b.com", "name": "A", "password": "password123"}


@pytest.fixture()
def code_config(tmp_path, monkeypatch):
    """Point config at a temp file that requires a known setup code."""
    cf = tmp_path / "celerp" / "config.toml"
    monkeypatch.setenv("CELERP_CONFIG", str(cf))
    code = "abcd1234"
    write_config({
        "database": {"url": "postgresql+asyncpg://x/y"},
        "auth": {"jwt_secret": "s" * 64, "setup_code_hash": hashlib.sha256(code.encode()).hexdigest()},
        "server": {"api_port": 8000, "ui_port": 8080, "headless": True},
        "cloud": {"token": ""},
    })
    return code


# ── API guard ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_register_rejected_without_code(client, code_config):
    r = await client.post("/auth/register", json=_REG)
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_register_rejected_with_wrong_code(client, code_config):
    r = await client.post("/auth/register", json={**_REG, "setup_code": "wrong"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_register_succeeds_with_code_and_consumes_it(client, code_config):
    r = await client.post("/auth/register", json={**_REG, "setup_code": code_config})
    assert r.status_code == 200, r.text
    # One-time: the hash is cleared, and the headless marker is preserved.
    cfg = read_config()
    assert not cfg.get("auth", {}).get("setup_code_hash")
    assert cfg.get("server", {}).get("headless") is True


@pytest.mark.asyncio
async def test_bootstrap_status_flags_setup_code_required(client, code_config):
    r = await client.get("/auth/bootstrap-status")
    assert r.json()["setup_code_required"] is True


@pytest.mark.asyncio
async def test_no_code_required_by_default(client, tmp_path, monkeypatch):
    cf = tmp_path / "celerp" / "config.toml"
    monkeypatch.setenv("CELERP_CONFIG", str(cf))
    write_config({"database": {"url": "postgresql+asyncpg://x/y"},
                  "auth": {"jwt_secret": "s" * 64},
                  "server": {"api_port": 8000, "ui_port": 8080}, "cloud": {"token": ""}})
    r = await client.post("/auth/register", json=_REG)
    assert r.status_code == 200, r.text
    assert (await client.get("/auth/bootstrap-status")).json()["setup_code_required"] is False


# ── CLI: `init --no-start` mints the code + headless marker ──────────────────

@pytest.fixture()
def tmp_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CELERP_CONFIG", str(tmp_path / "celerp" / "config.toml"))


def test_init_no_start_mints_setup_code(tmp_config):
    runner = CliRunner()
    with patch("celerp.cli._test_db", return_value=None), \
         patch("celerp.cli._init_database"), \
         patch("celerp.cli._start") as mock_start:
        result = runner.invoke(main, ["init", "--no-start",
                                      "--db-url", "postgresql+asyncpg://celerp:celerp@localhost/celerp"])
    assert result.exit_code == 0, result.output
    mock_start.assert_not_called()

    cfg = _read_config()
    stored = cfg["auth"]["setup_code_hash"]
    assert stored
    assert cfg["server"]["headless"] is True

    code_file = _config_path().parent / "setup-code"
    assert code_file.exists()
    code = code_file.read_text().strip()
    assert len(code) == 32  # token_hex(16): 128 bits of setup capability entropy
    int(code, 16)  # and it is entirely hexadecimal
    assert hashlib.sha256(code.encode()).hexdigest() == stored
    assert "Setup code:" in result.output


def test_setup_form_shows_code_field_only_when_required():
    from fasthtml.common import to_xml
    from ui.routes.auth import _setup_form
    assert 'name="setup_code"' in to_xml(_setup_form({}, setup_code_required=True))
    assert 'name="setup_code"' not in to_xml(_setup_form({}, setup_code_required=False))


_INIT = ["init", "--no-start", "--db-url", "postgresql+asyncpg://celerp:celerp@localhost/celerp"]


def _init(args=_INIT):
    with patch("celerp.cli._test_db", return_value=None), patch("celerp.cli._init_database"):
        return CliRunner().invoke(main, args)


def _assert_code_shown_and_accepted(result):
    code = (_config_path().parent / "setup-code").read_text().strip()
    assert result.exit_code == 0, result.output
    assert f"Setup code: {code}" in result.output
    assert hashlib.sha256(code.encode()).hexdigest() == _read_config()["auth"]["setup_code_hash"]


def test_init_cut_off_while_saving_the_setup_code_can_be_run_again(tmp_config):
    """A disk that fills up on the setup-code file leaves no config asking for a code nobody has:
    the same command, run again, finishes the install."""
    real = Path.write_text

    def disk_full(self, *a, **k):
        if self.name == "setup-code":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, *a, **k)

    with patch.object(Path, "write_text", disk_full):
        assert _init().exit_code != 0
    _assert_code_shown_and_accepted(_init())


@pytest.mark.parametrize("kept", [True, False], ids=["code-file-kept", "code-file-lost"])
def test_init_on_an_unclaimed_install_shows_a_working_setup_code(tmp_config, kept):
    _init()
    code_file = _config_path().parent / "setup-code"
    before, jwt = code_file.read_text(), _read_config()["auth"]["jwt_secret"]
    if not kept:
        code_file.unlink()
    result = _init()
    _assert_code_shown_and_accepted(result)
    assert (code_file.read_text() == before) is kept
    assert _read_config()["auth"]["jwt_secret"] == jwt
    assert "`celerp init --force` to erase all data" in result.output


def test_init_on_a_claimed_install_makes_no_setup_code(tmp_config):
    _init()
    clear_setup_code()
    result = _init()
    assert "Already initialized" in result.output and "Setup code:" not in result.output
    assert not (_config_path().parent / "setup-code").exists()
    assert not _read_config()["auth"].get("setup_code_hash")


@pytest.mark.asyncio
async def test_init_that_starts_the_servers_also_needs_the_setup_code(tmp_config, client):
    """An install made by plain `celerp init` cannot be claimed without the code it printed,
    and its servers keep the same network binding as before."""
    runner = CliRunner()
    with patch("celerp.cli._test_db", return_value=None), \
         patch("celerp.cli._init_database"), \
         patch("celerp.cli._start") as mock_start:
        result = runner.invoke(main, ["init",
                                      "--db-url", "postgresql+asyncpg://celerp:celerp@localhost/celerp"])
    assert result.exit_code == 0, result.output
    mock_start.assert_called_once()
    assert not _read_config()["server"].get("headless")
    code = (_config_path().parent / "setup-code").read_text().strip()
    assert f"Setup code: {code}" in result.output

    assert (await client.post("/auth/register", json=_REG)).status_code == 403
    r = await client.post("/auth/register", json={**_REG, "setup_code": code})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_registration_succeeds_if_post_commit_setup_code_cleanup_is_busy(
    client, code_config,
):
    """The admin row is already authoritative once committed; a config-lock
    timeout during cleanup must not tell the operator registration failed."""
    from unittest.mock import patch

    with patch("celerp.config._update_config", side_effect=TimeoutError("busy")):
        r = await client.post(
            "/auth/register", json={**_REG, "setup_code": code_config})

    assert r.status_code == 200, r.text
    assert r.json().get("access_token")
    status = await client.get("/auth/bootstrap-status")
    assert status.json()["bootstrapped"] is True


# ── The setup-code step before a first-run upload ────────────────────────────

_FIRST_RUN_PAGES = ("/setup/import-backup", "/setup/restore-backup", "/setup/migrate")


def _ui_bridged():
    """A UI client whose API calls reach the test API app."""
    import httpx
    from celerp.main import app as api_app
    from ui.app import app as ui_app

    def _bridged(tok=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {tok}"} if tok is not None else {})}
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://test",
                                 headers=merged, timeout=timeout, follow_redirects=follow_redirects)
    return (patch("ui.api_client._local_client", _bridged),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://test"))


@pytest.mark.asyncio
async def test_the_setup_code_check_answers_without_using_the_code(client, code_config):
    from ui.i18n import refusal_text, t
    r = await client.post("/auth/setup-code/check", headers={"X-Setup-Code": "wrong"})
    assert r.status_code == 403 and refusal_text(r.json()["detail"]) == t("auth.setup_code_invalid", "en")
    r = await client.post("/auth/setup-code/check")
    assert r.status_code == 403
    r = await client.post("/auth/setup-code/check", headers={"X-Setup-Code": code_config})
    assert r.status_code == 200 and r.json() == {"setup_code_required": True}
    assert read_config()["auth"]["setup_code_hash"]  # checked, never used up


@pytest.mark.asyncio
@pytest.mark.parametrize("page", _FIRST_RUN_PAGES)
async def test_a_first_run_upload_page_asks_for_the_setup_code_first(client, code_config, page):
    """The page asks for the setup code and says what comes next; a wrong code is refused
    with the same words the setup routes use; the right one opens the upload."""
    from ui.i18n import t
    from ui.routes.migrations import SETUP_CODE_COOKIE
    bridge, ui = _ui_bridged()
    with bridge:
        async with ui:
            r = await ui.get(page)
            assert r.status_code == 200, r.text
            assert t("setup.code_first", "en") in r.text and 'name="setup_code"' in r.text
            assert 'type="file"' not in r.text
            assert 'href="/setup"' in r.text and "celerpGoOnEscape" in r.text

            r = await ui.post("/setup/setup-code", data={"setup_code": "wrong", "next": page})
            assert r.status_code == 200 and t("auth.setup_code_invalid", "en") in r.text
            assert SETUP_CODE_COOKIE not in r.headers.get("set-cookie", "")

            r = await ui.post("/setup/setup-code", data={"setup_code": code_config, "next": page})
            assert r.status_code == 303 and r.headers["location"] == page
            cookie = r.headers["set-cookie"]
            assert SETUP_CODE_COOKIE in cookie and "HttpOnly" in cookie and "Path=/setup;" in cookie
            ui.cookies.set(SETUP_CODE_COOKIE, code_config)
            r = await ui.get(page)
            assert r.status_code == 200 and 'type="file"' in r.text and 'name="setup_code"' not in r.text
    assert read_config()["auth"]["setup_code_hash"]


@pytest.mark.asyncio
async def test_the_setup_code_step_only_returns_to_a_setup_page(client, code_config):
    bridge, ui = _ui_bridged()
    with bridge:
        async with ui:
            r = await ui.post("/setup/setup-code", data={"setup_code": code_config, "next": "https://elsewhere.example/"})
    assert r.status_code == 303 and r.headers["location"] == "/setup"


@pytest.mark.asyncio
@pytest.mark.parametrize("page", _FIRST_RUN_PAGES)
async def test_without_a_setup_code_the_upload_page_opens_at_once(client, tmp_path, monkeypatch, page):
    cf = tmp_path / "celerp" / "config.toml"
    monkeypatch.setenv("CELERP_CONFIG", str(cf))
    write_config({"database": {"url": "postgresql+asyncpg://x/y"}, "auth": {"jwt_secret": "s" * 64}})
    bridge, ui = _ui_bridged()
    with bridge:
        async with ui:
            r = await ui.get(page)
    assert r.status_code == 200 and 'type="file"' in r.text and 'name="setup_code"' not in r.text



@pytest.mark.asyncio
@pytest.mark.parametrize("status, dropped", [(403, True), (503, False)])
async def test_a_held_setup_code_is_dropped_only_when_it_is_wrong(monkeypatch, status, dropped):
    """Before an upload, a held code the API calls wrong (403) is dropped and asked again; a
    refusal for any other reason (the server unavailable) keeps it for the next try."""
    from starlette.requests import Request
    from ui.api_client import APIError
    from ui.routes import migrations

    async def refuse(code):
        raise APIError(status, "refused")
    monkeypatch.setattr(migrations.api, "check_setup_code", refuse)
    page = "/setup/import-backup"
    request = Request({"type": "http", "method": "POST", "path": page, "query_string": b"", "scheme": "http",
                       "server": ("localhost", 80), "headers": [
                           (b"host", b"localhost"), (b"cookie", f"{migrations.SETUP_CODE_COOKIE}=held".encode())]})
    resp = await migrations.setup_code_step(request, page, check=True)
    assert resp is not None
    assert (migrations.SETUP_CODE_COOKIE in resp.headers.get("set-cookie", "")) is dropped
