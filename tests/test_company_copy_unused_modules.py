# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A company copy made where an extra module was on but never used restores without that
module: it is named before and after the restore, and stays off in the restored company."""

from __future__ import annotations

import pytest

from celerp.modules import loader
from celerp.modules.registry import get_enabled
from company_backup_support import auth, confirm, download, read
from migration_support import real_client, real_engine  # noqa: F401
from test_company_backup import (
    _BK_MODULE, _bk_edit_manifest, _bk_fake_module, _bk_local, _bk_module_backup, _bk_drop, _bk_restore_new,
    _bk_uninstall_module, _r_scalar)
from test_company_backup_ui import _page, _setup, _upload_and_preview, ui  # noqa: F401
from test_company_copy_temporary import BASE, _restored
from ui.i18n import t

pytestmark = pytest.mark.asyncio

_ABSENT = "zz-absent"


@pytest.fixture(autouse=True)
def _files_here(monkeypatch, tmp_path):
    _bk_local(monkeypatch, tmp_path)


def _with_module(data: bytes, name: str = _ABSENT, version: str = "1.0.0", settings: dict | None = None) -> bytes:
    def change(m):
        m["modules"]["enabled"].append(name)
        m["modules"]["versions"][name] = version
        m["company"]["settings"].update(settings or {})
    return _bk_edit_manifest(data, change)


async def _settings(engine, cid) -> dict:
    return await _r_scalar(engine, "SELECT settings FROM companies WHERE id = CAST(:c AS uuid)", c=str(cid))


async def test_restores_without_a_module_that_holds_nothing(real_engine, real_client):
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok))
    preview = (await read(real_client, tok, data)).json()
    assert preview["modules_ready"] is True
    assert [m["name"] for m in preview["modules_left_off"]] == [_ABSENT]
    assert _ABSENT not in {m["name"] for m in preview["modules"]}
    new = await _bk_restore_new(real_client, tok, data)
    settings = await _settings(real_engine, new)
    assert _ABSENT not in get_enabled(settings)
    assert get_enabled(settings) == {m["name"] for m in preview["modules"]}
    assert settings["restored_backup"]["modules_left_off"] == [loader.module_label(_ABSENT)]
    notice = await _r_scalar(real_engine, "SELECT body FROM notifications WHERE company_id = CAST(:c AS uuid) "
                                          "AND title = :t", c=new, t=t("company_backup.modules_left_off.title", "en"))
    assert loader.module_label(_ABSENT) in notice


@pytest.mark.parametrize("key", ["zz_absent", "zz-absent", "zz_absent_rates"])
async def test_a_module_with_data_only_in_settings_is_required(real_engine, real_client, key):
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok), settings={key: {"rate": 5}})
    preview = await read(real_client, tok, data)
    assert preview.json()["modules_ready"] is False and preview.json()["modules_left_off"] == []
    refused = await real_client.post("/company-backups/restore", json=confirm(preview), headers=auth(tok))
    assert refused.status_code == 409 and refused.json()["code"] == "modules_required"


async def test_an_emptied_setting_is_not_data(real_engine, real_client):
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok), settings={"zz_absent": {}})
    assert (await read(real_client, tok, data)).json()["modules_ready"] is True


async def test_every_missing_module_is_required_when_records_name_no_owner(
        real_engine, real_client, tmp_path, monkeypatch):
    """The copy holds rows of a table no module here owns: any missing module may own them."""
    try:
        _, tok, _, data = await _bk_module_backup(real_engine, real_client, tmp_path, monkeypatch)
        _bk_uninstall_module(tmp_path, monkeypatch)
        preview = (await read(real_client, tok, _with_module(data))).json()
        assert {m["name"] for m in preview["modules"] if m["status"] == "missing"} == {_BK_MODULE, _ABSENT}
        assert preview["modules_left_off"] == []
    finally:
        await _bk_drop(real_engine, "zz_widgets")


async def test_a_module_that_a_needed_module_depends_on_is_required(real_engine, real_client, tmp_path, monkeypatch):
    pkg = _bk_fake_module(tmp_path, monkeypatch)
    manifest = pkg / "__init__.py"
    manifest.write_text(manifest.read_text().replace('"version"', f'"depends_on": ["{_ABSENT}"], "version"', 1))
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok), _BK_MODULE, settings={"zz_widgets": {"rate": 5}})
    preview = (await read(real_client, tok, _with_module(data))).json()
    assert _ABSENT in {m["name"] for m in preview["modules"] if m["status"] == "missing"}
    assert preview["modules_left_off"] == []


async def test_an_older_version_here_stays_on_when_it_holds_nothing(real_engine, real_client, tmp_path, monkeypatch):
    _bk_fake_module(tmp_path, monkeypatch, version="1.0.0")
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok), _BK_MODULE, "2.0.0")
    new = await _bk_restore_new(real_client, tok, data)
    assert _BK_MODULE in get_enabled(await _settings(real_engine, new))


async def test_the_pages_name_the_module_before_and_after(ui, real_engine, real_client):
    _, _, tok = await _setup(real_engine)
    data = _with_module(await download(real_client, tok))
    ui.cookies.set("celerp_token", tok)
    said = t("company_backup.modules_left_off.body", "en", names=loader.module_label(_ABSENT))
    page = await _upload_and_preview(ui, BASE, data)
    assert said in _page(page)
    assert f'action="{BASE}/restore"' in page.text and f'action="{BASE}/import-module"' not in page.text
    await _restored(ui, _page(page))
    assert said in _page(await ui.get(f"{BASE}/done"))
