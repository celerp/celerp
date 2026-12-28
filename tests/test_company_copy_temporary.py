# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A temporary problem while a company copy is restored keeps the uploaded file: the same
upload is restored once the problem has passed."""

from __future__ import annotations

import errno

import pytest
from sqlalchemy import text

from celerp.services import company_backup as cb
from company_backup_support import download
from migration_support import OWNER_EMAIL, OWNER_PASSWORD, count, real_client, real_engine  # noqa: F401
from test_company_backup import _r_cloud, _r_cloud_files, _r_trigger
from test_company_backup_ui import _cookie, _hidden, _page, _setup, _stages, _upload_and_preview, ui  # noqa: F401
from test_company_reset_restore import BASE as START_BASE, _reset_last_company, _sign_in
from ui.i18n import t
from ui.routes.company_backup import UPLOAD_COOKIE

pytestmark = pytest.mark.asyncio

BASE = "/settings/restore-backup"


async def _previewed(ui, engine, client):
    _, cid, tok = await _setup(engine)
    data = await download(client, tok)
    ui.cookies.set("celerp_token", tok)
    return cid, _page(await _upload_and_preview(ui, BASE, data))


async def _restored(ui, page: str, base: str = BASE, **fields):
    r = await ui.post(f"{base}/restore", data={**_hidden(page), **fields})
    assert r.status_code == 303, _page(r)[:3000]


async def test_another_restore_running_keeps_the_upload(ui, real_engine, real_client, tmp_path):
    cid, page = await _previewed(ui, real_engine, real_client)
    async with real_engine.begin() as other:
        await other.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                            {"k": f"{cb.CLAIM}source:{cid}"})
        page = _page(await ui.post(f"{BASE}/restore", data=_hidden(page)))
    assert t(cb.OTHER_RESTORE_RUNNING) in page
    assert len(_stages(tmp_path)) == 1
    await _restored(ui, page)
    assert await count(real_engine, "companies") == 2


async def test_full_disk_for_an_attachment_keeps_the_upload(ui, real_engine, real_client, tmp_path, monkeypatch):
    _, cid, tok = await _setup(real_engine)
    cloud = _r_cloud(monkeypatch)
    await _r_cloud_files(real_engine, cloud, cid)
    data = await download(real_client, tok)
    ui.cookies.set("celerp_token", tok)
    page = _page(await _upload_and_preview(ui, BASE, data))
    store = cloud.store

    async def full(*args):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(cloud, "store", full)
    page = _page(await ui.post(f"{BASE}/restore", data=_hidden(page)))
    assert t(cb.ATTACHMENT_FAILED) in page
    assert len(_stages(tmp_path)) == 1
    monkeypatch.setattr(cloud, "store", store)
    await _restored(ui, page)


async def test_full_disk_for_the_records_says_so_and_keeps_the_upload(ui, real_engine, real_client, tmp_path):
    _, page = await _previewed(ui, real_engine, real_client)
    async with _r_trigger(real_engine, "projections", "RAISE EXCEPTION USING ERRCODE = '53100', MESSAGE = 'full';", "true"):
        page = _page(await ui.post(f"{BASE}/restore", data=_hidden(page)))
    assert t(cb.DISK_FULL) in page
    assert len(_stages(tmp_path)) == 1
    await _restored(ui, page)


async def test_upload_during_a_database_update_is_kept(ui, real_engine, real_client, tmp_path, monkeypatch):
    import celerp.db
    _, _, tok = await _setup(real_engine)
    data = await download(real_client, tok)
    ui.cookies.set("celerp_token", tok)
    with monkeypatch.context() as busy:
        async def updating(_conn):
            return False
        busy.setattr(celerp.db, "share_schema", updating)
        r = await ui.post(f"{BASE}/read", files={"file": ("alpha.celerp-company", data, "application/octet-stream")})
        ui.cookies.set(UPLOAD_COOKIE, _cookie(r, UPLOAD_COOKIE), path=BASE)
        waiting = await ui.get(f"{BASE}/staged")
    for answer in (r, waiting):
        assert t("company_backup.err_updating_restore") in _page(answer)
        assert f'href="{BASE}/staged"' in _page(answer)
    assert len(_stages(tmp_path)) == 1
    await _restored(ui, _page(await ui.get(f"{BASE}/staged")))


async def test_login_with_no_company_tries_the_same_upload_again(ui, real_engine, real_client, tmp_path, monkeypatch):
    _, data = await _reset_last_company(real_client, real_engine)
    ui.cookies.clear()
    await _sign_in(ui)
    page = _page(await _upload_and_preview(ui, START_BASE, data))
    login = {"email": OWNER_EMAIL, "password": OWNER_PASSWORD}
    claim = cb._claim

    async def busy(session, backup_id, source):
        raise cb.BackupError(409, t(cb.RESTORE_RUNNING), cb.TRY_AGAIN)
    monkeypatch.setattr(cb, "_claim", busy)
    page = _page(await ui.post(f"{START_BASE}/restore", data={**_hidden(page), **login}))
    assert t(cb.RESTORE_RUNNING) in page and 'name="password"' in page
    monkeypatch.setattr(cb, "_claim", claim)
    await _restored(ui, page, START_BASE, **login)
    assert await count(real_engine, "companies") == 1
