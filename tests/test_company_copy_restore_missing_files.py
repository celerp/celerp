# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A company copy without one of its attached files restores: the books come in whole, the
file is listed before and after the restore and marked missing on its record."""

from __future__ import annotations

import errno
import json

import pytest

from celerp.services import attachments
from celerp.services import company_backup as cb
from company_backup_support import auth, download, manifest, members, read, rezip
from migration_support import count, real_client, real_engine  # noqa: F401
from test_company_backup import (
    _bk_file, _bk_local, _bk_local_file, _bk_restore_new, _bk_set_data, _bk_with_attachment, _r_scalar)
from test_company_backup_ui import _page, _setup, _upload_and_preview, ui  # noqa: F401
from test_company_copy_temporary import BASE, _restored
from ui.components.files import files_section
from ui.i18n import t

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _files_here(monkeypatch, tmp_path):
    _bk_local(monkeypatch, tmp_path)


async def _source(engine, client, tmp_path):
    """A company whose one record has two photos, and its complete copy."""
    user, cid, tok = await _setup(engine)
    files = [{"id": n, "url": _bk_local_file(tmp_path, cid, f"{n}.png", n.encode()), "mime": "image/png",
              "filename": f"{n}-photo.png"} for n in ("front", "back")]
    await _bk_set_data(engine, cid, {"name": "Blue ring", "attachments": files})
    return user, cid, tok, await download(client, tok)


def _without_back(data: bytes, how: str) -> bytes:
    """The copy with its file back.png gone or damaged."""
    parts = members(data)
    member = "attachments/back.png"
    if how == "damaged":
        return rezip({**parts, member: b"other"})
    del parts[member]
    if how == "unlisted":
        m = json.loads(parts["manifest.json"])
        m["attachments"] = [f for f in m["attachments"] if f["name"] != "back.png"]
        parts["manifest.json"] = json.dumps(m).encode()
    return rezip(parts)


async def _files_of(engine, cid) -> list[dict]:
    state = await _r_scalar(engine, "SELECT state FROM projections WHERE company_id = CAST(:c AS uuid) "
                                    "AND state ->> 'name' = 'Blue ring'", c=str(cid))
    return state["attachments"]


@pytest.mark.parametrize("how", ["absent", "damaged", "unlisted"])
async def test_restores_the_books_and_marks_the_file(real_engine, real_client, tmp_path, how):
    _, _, tok, data = await _source(real_engine, real_client, tmp_path)
    data = _without_back(data, how)
    preview = await read(real_client, tok, data)
    assert preview.status_code == 200, preview.text
    assert [(f["name"], f["record"]) for f in preview.json()["missing_files"]] == [("back-photo.png", "Blue ring")]
    new = await _bk_restore_new(real_client, tok, data)
    front, back = await _files_of(real_engine, new)
    assert await attachments.read_company_file(new, front["url"], 100) == b"front"
    assert not attachments.is_missing_file(front["url"]) and attachments.is_missing_file(back["url"])
    assert back["filename"] == "back-photo.png"
    notice = await _r_scalar(real_engine, "SELECT body FROM notifications WHERE company_id = CAST(:c AS uuid) "
                                          "AND title = :t", c=new, t=t("company_backup.files_missing.title", "en"))
    assert "back-photo.png (Blue ring)" in notice


async def test_a_complete_copy_lists_nothing(real_engine, real_client, tmp_path):
    _, _, tok, data = await _source(real_engine, real_client, tmp_path)
    assert (await read(real_client, tok, data)).json()["missing_files"] == []
    new = await _bk_restore_new(real_client, tok, data)
    settings = await _r_scalar(real_engine, "SELECT settings FROM companies WHERE id = CAST(:c AS uuid)", c=new)
    assert "missing_files" not in settings["restored_backup"]
    assert not await _r_scalar(real_engine, "SELECT count(*) FROM notifications WHERE company_id = CAST(:c AS uuid) "
                                            "AND title = :t", c=new, t=t("company_backup.files_missing.title", "en"))


async def test_a_copy_made_without_a_file_restores_and_is_copied_again(real_engine, real_client, tmp_path):
    _, cid, tok, _ = await _source(real_engine, real_client, tmp_path)
    (tmp_path / "static" / "attachments" / str(cid) / "back.png").unlink()
    r = await real_client.get("/company-backups/download", params={"without_files": "true"}, headers=auth(tok))
    assert r.status_code == 200, r.text
    new = await _bk_restore_new(real_client, tok, r.content)
    out = tmp_path / "again.celerp-company"
    again = await cb.export_company_snapshot(new, out)
    assert [(f["name"], f["record"]) for f in again["missing_attachments"]] == [("back-photo.png", "Blue ring")]
    assert [f["name"] for f in cb.read_backup(out).missing_files] == ["back-photo.png"]


@pytest.mark.parametrize("name", ["evil.html", "evil.svg", "evil.png.html", "evil", ".png"])
async def test_a_file_of_an_unstored_type_is_never_stored(real_engine, real_client, tmp_path, name):
    """A copy cannot plant a page that runs in the app: the file is listed and left out."""
    _, cid, tok, data = await _source(real_engine, real_client, tmp_path)
    body = b"<html><script>document.title = 'x'</script></html>"
    data = _bk_with_attachment(data, name, f"/static/attachments/{cid}/{name}", body)
    assert [f["name"] for f in (await read(real_client, tok, data)).json()["missing_files"]] == [name]
    new = await _bk_restore_new(real_client, tok, data)
    stored = {f.name for f in (tmp_path / "static" / "attachments" / new).iterdir()}
    assert stored == {"front.png", "back.png"}


async def test_a_damaged_table_still_refuses(real_engine, real_client, tmp_path):
    user, _, tok, data = await _source(real_engine, real_client, tmp_path)
    parts = members(_without_back(data, "absent"))
    parts["tables/ledger.jsonl"] = parts["tables/ledger.jsonl"].replace(b"Blue ring", b"Gold ring")
    with pytest.raises(cb.BackupError) as err:
        cb.read_backup(_bk_file(tmp_path, rezip(parts)))
    assert err.value.detail == t(cb.DAMAGED)


async def test_a_name_this_computer_cannot_hold_is_stored_under_another(real_engine, real_client, tmp_path,
                                                                        monkeypatch):
    _, _, tok, data = await _source(real_engine, real_client, tmp_path)
    real = attachments.LocalBackend.store

    async def store(self, company_id, att_id, content, mime):
        if att_id == "back":
            raise OSError(errno.EINVAL, "Invalid argument")
        return await real(self, company_id, att_id, content, mime)

    monkeypatch.setattr(attachments.LocalBackend, "store", store)
    new = await _bk_restore_new(real_client, tok, data)
    _, back = await _files_of(real_engine, new)
    assert await attachments.read_company_file(new, back["url"], 100) == b"back"


async def test_the_pages_list_the_file_before_and_after(ui, real_engine, real_client, tmp_path):
    _, _, tok, data = await _source(real_engine, real_client, tmp_path)
    ui.cookies.set("celerp_token", tok)
    page = _page(await _upload_and_preview(ui, BASE, _without_back(data, "absent")))
    assert "back-photo.png (Blue ring)" in page and "front-photo.png" not in page
    await _restored(ui, page)
    assert await count(real_engine, "companies") == 2
    done = _page(await ui.get(f"{BASE}/done"))
    assert "back-photo.png (Blue ring)" in done and t("company_backup.attach_again") in done


async def test_the_record_marks_the_missing_file():
    from fasthtml.common import to_xml
    url = attachments.missing_file_url("c1")
    assert url != attachments.missing_file_url("c1")
    files = [{"id": "a", "filename": "back.png", "url": url}, {"id": "b", "filename": "front.png", "url": "/x/b.png"}]
    assert to_xml(files_section("item", "i1", files)).count(t("files.missing")) == 1
