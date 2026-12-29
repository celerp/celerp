# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One attached file that is missing or cannot be read does not stop a company copy: the
copy is made without it, and the page and the copy list it."""

from __future__ import annotations

import pytest

from celerp.services import company_backup as cb
from company_backup_support import auth, download, manifest
from migration_support import real_client, real_engine  # noqa: F401
from test_company_backup import _bk_local, _bk_local_file, _bk_set_data, _r_cloud
from test_company_backup_ui import _page, _setup, ui  # noqa: F401
from ui.i18n import refusal_text, t

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _files_here(monkeypatch, tmp_path):
    _bk_local(monkeypatch, tmp_path)

DOWNLOAD = "/company-backup/download"


async def _with_files(engine, tmp_path, *more: dict):
    """A company whose one record has a photo that is there and files that are not."""
    user, cid, tok = await _setup(engine)
    here = _bk_local_file(tmp_path, cid, "here.png", b"photo")
    gone = f"/static/attachments/{cid}/gone.png"
    await _bk_set_data(engine, cid, {"name": "Blue ring", "attachments": [
        {"url": here, "mime": "image/png", "filename": "front.png"},
        {"url": gone, "mime": "image/png", "filename": "back.png"}, *more]})
    return user, cid, tok, gone


async def test_download_lists_the_missing_file_then_makes_the_copy_without_it(ui, real_engine, real_client, tmp_path):
    _, _, tok, gone = await _with_files(real_engine, tmp_path)
    ui.cookies.set("celerp_token", tok)
    page = _page(await ui.get(DOWNLOAD))
    assert "back.png" in page and "Blue ring" in page and "front.png" not in page
    assert f'href="{DOWNLOAD}?without_files=true"' in page and f'href="{DOWNLOAD}"' in page
    r = await ui.get(DOWNLOAD, params={"without_files": "true"})
    assert r.status_code == 200, _page(r)[:2000]
    m = manifest(r.content)
    assert [a["name"] for a in m["attachments"]] == ["here.png"]
    assert m["missing_attachments"] == [{"url": gone, "name": "back.png", "record": "Blue ring"}]


async def test_a_file_left_in_cloud_storage_is_listed(real_engine, real_client, tmp_path):
    """New files are kept on this computer again: one still in cloud storage is named, not passed over."""
    _, cid, tok, _ = await _with_files(real_engine, tmp_path)
    await _bk_set_data(real_engine, cid, {"name": "Blue ring", "attachments": [
        {"url": f"https://s3.example.test/files/attachments/{cid}/scan.png", "mime": "image/png", "filename": "front.png"}]})
    r = await real_client.get("/company-backups/download", headers=auth(tok))
    assert (r.status_code, r.json()["code"]) == (409, "files_missing")
    assert [f["record"] for f in r.json()["missing_files"]] == ["Blue ring"]


async def test_a_file_of_a_type_celerp_does_not_store_is_left_out_and_listed(real_engine, real_client, tmp_path):
    _, cid, tok, _ = await _with_files(real_engine, tmp_path)
    odd = _bk_local_file(tmp_path, cid, "notes.xyz", b"notes")
    await _bk_set_data(real_engine, cid, {"name": "Blue ring", "attachments": [{"url": odd, "filename": "notes.xyz"}]})
    r = await real_client.get("/company-backups/download", headers=auth(tok))
    assert (r.status_code, r.json()["code"]) == (409, "files_missing")
    assert [f["name"] for f in r.json()["missing_files"]] == ["notes.xyz"]


async def test_two_files_stored_under_one_name_both_travel(real_engine, real_client, tmp_path, monkeypatch):
    cloud = _r_cloud(monkeypatch)
    _, cid, tok = await _setup(real_engine)
    local, remote = _bk_local_file(tmp_path, cid, "a.png", b"local"), cloud.url(cid, "a.png")
    cloud.files[remote] = b"remote"
    await _bk_set_data(real_engine, cid, {"name": "Ring", "attachments": [{"url": local}, {"url": remote}]})
    m = manifest(await download(real_client, tok))
    assert {a["url"] for a in m["attachments"]} == {local, remote}
    assert len({a["name"] for a in m["attachments"]}) == 2


async def test_unreachable_cloud_storage_is_asked_once(real_engine, real_client, tmp_path, monkeypatch):
    cloud = _r_cloud(monkeypatch)
    _, cid, tok = await _setup(real_engine)
    await _bk_set_data(real_engine, cid, {"name": "Ring", "attachments": [
        {"url": cloud.url(cid, f"{n}.png")} for n in "abc"]})
    asked = []

    async def unreachable(company_id, url, max_bytes):
        asked.append(url)
        raise RuntimeError("no connection")
    monkeypatch.setattr(cloud, "read", unreachable)
    r = await real_client.get("/company-backups/download", headers=auth(tok))
    assert r.status_code == 409 and len(r.json()["missing_files"]) == 3
    assert len(asked) == 1


async def test_sending_a_copy_asks_before_leaving_files_out(ui, real_engine, tmp_path, monkeypatch):
    from celerp.services import company_handoff_sender as sender
    _, _, tok, _ = await _with_files(real_engine, tmp_path)
    ui.cookies.set("celerp_token", tok)
    sent = []

    async def send(*, export, **_):
        await export(tmp_path / "sent.celerp-company")
        sent.append(manifest((tmp_path / "sent.celerp-company").read_bytes()))
        return {"id": "x", "link": "https://example.test/x"}
    monkeypatch.setattr(sender, "send_company_backup", send)
    form = {"operation_id": "8c1f6a52-3b7e-4d0a-9f25-6e4b1d7c2a90", "key": "A" * 43, "firm_name": "Example Accounting",
            "recipient": "client@example.test", "reply_to": "firm@example.test"}
    page = _page(await ui.post("/settings/company-handoff", data=form))
    assert "back.png" in page and 'name="without_files"' in page and form["recipient"] in page
    assert not sent
    await ui.post("/settings/company-handoff", data={**form, "without_files": "true"})
    assert [f["name"] for f in sent[0]["missing_attachments"]] == ["back.png"]


async def test_replace_saves_a_company_without_its_missing_file(real_engine, tmp_path):
    _, cid, _, _ = await _with_files(real_engine, tmp_path)
    _, kept = await cb._keep_backup(cid, "Alpha Trading")
    assert [f["name"] for f in kept["missing_attachments"]] == ["back.png"]
    [item] = await cb.kept_backups(cid)
    assert [f["name"] for f in item["missing_files"]] == ["back.png"]


async def test_replace_never_deletes_a_file_it_could_not_save(real_engine, tmp_path, monkeypatch):
    from celerp.services import attachments
    _, cid, _, gone = await _with_files(real_engine, tmp_path)
    _bk_local_file(tmp_path, cid, "gone.png", b"on disk")
    read = attachments.read_company_file

    async def failing(company_id, url, max_bytes):
        if url == gone:
            raise OSError("disk error")
        return await read(company_id, url, max_bytes)
    monkeypatch.setattr(attachments, "read_company_file", failing)
    with pytest.raises(cb.BackupError) as err:
        await cb._keep_backup(cid, "Alpha Trading")
    assert err.value.code == "not_backed_up" and "back.png" in refusal_text(err.value.detail)
    assert await cb.kept_backups(cid) == []


async def test_the_saved_copies_page_lists_a_missing_file():
    from fasthtml.common import to_xml

    from ui.routes.company_backup import _saved_table
    html = to_xml(_saved_table([{"id": "a" * 32, "company_name": "Alpha", "missing_files": [
        {"name": "back.png", "record": "Blue ring"}]}], "Alpha"))
    assert "back.png" in html and t("company_backup.files_not_in_copy") in html
