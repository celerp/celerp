# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Opening a company copy where that company already exists: the preview offers to replace
it, side by side with what would be lost; only its owner replaces it, typing its name; a
backup is taken first and kept, and Undo puts the previous version back."""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

import mutation_observer
from company_backup_support import download, manifest, member, members, owner, read, rezip, token
from migration_support import auth, real_client, real_engine  # noqa: F401
from company_backup_support import _data_dir  # noqa: F401
from ui.i18n import refusal_text

pytestmark = pytest.mark.asyncio

_SEED_PATH = Path(__file__).resolve().parent.parent / "scripts" / "seed_demo.py"
_spec = importlib.util.spec_from_file_location("seed_demo_replace", _SEED_PATH)
seed_demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_demo)

NAME = "Demo Trading"


async def _demo(client) -> tuple[str, list[dict]]:
    """The demo company, registered and seeded through the API; its owner's token."""
    registered = await client.post("/auth/register", json={
        "company_name": NAME, "email": "demo-owner@example.test", "name": "Demo Owner", "password": "demopw1234"})
    assert registered.status_code == 200, registered.text
    tok = registered.json()["access_token"]
    await seed_demo.seed_items(client, tok)
    contacts = await seed_demo.seed_contacts(client, tok)
    await seed_demo.seed_docs(client, tok, contacts, "invoice", 4)
    return tok, contacts


async def _docs(engine, company_id) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text(
            "SELECT count(*) FROM projections WHERE company_id = :c AND entity_type = 'doc'"),
            {"c": uuid.UUID(str(company_id))})).scalar_one()


async def _companies(engine) -> list[tuple[str, str]]:
    async with engine.connect() as conn:
        return [(str(i), n) for i, n in (await conn.execute(text("SELECT id, name FROM companies ORDER BY name"))).all()]


def _cid(tok: str) -> str:
    from jose import jwt
    return jwt.get_unverified_claims(tok)["company_id"]


async def _copy_then_more_work(client, engine):
    """A copy of the demo company, then two purchase orders entered after it was made."""
    tok, contacts = await _demo(client)
    data = await download(client, tok)
    await seed_demo.seed_docs(client, tok, contacts, "purchase_order", 2)
    return tok, data


async def test_copy_of_the_same_company_offers_replace_with_what_would_be_lost(real_client, real_engine):
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    preview = await read(real_client, tok, data)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    replace = body["replace"]
    assert replace["company_id"] == cid and replace["company_name"] == NAME and replace["can_replace"] is True
    current, incoming = replace["current"], replace["incoming"]
    assert current["documents"] == await _docs(real_engine, cid)
    assert incoming["documents"] == current["documents"] - 2
    assert incoming["items"] == current["items"] > 0
    assert current["last_changed"] > incoming["last_changed"]
    # The copy is older than the data here: the two purchase orders entered since would be lost.
    assert replace["older"]["documents"] == 2 and replace["older"]["since"] == incoming["last_changed"]
    assert replace["changed_after_copy"] >= 2
    # Opening it as a separate company stays available, under a name of its own.
    assert body["action"] == "create" and body["destination_name"] == f"{NAME} (Restored)"


async def test_a_connected_company_is_named_before_the_replace_is_confirmed(real_client, real_engine):
    """The preview names what must be disconnected first, and the replace refuses in words that fit it."""
    from celerp.models.connector_config import ConnectorConfig
    from sqlalchemy.ext.asyncio import AsyncSession
    tok, data = await _copy_then_more_work(real_client, real_engine)
    assert (await read(real_client, tok, data)).json()["replace"]["connected"] == []
    async with AsyncSession(real_engine) as s:
        s.add(ConnectorConfig(company_id=_cid(tok), connector="shopify"))
        await s.commit()
    preview = (await read(real_client, tok, data)).json()
    assert preview["replace"]["connected"] == ["Shopify"]
    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))
    assert r.status_code == 409, r.text
    assert refusal_text(r.json()["detail"]) == (
        "Disconnect Shopify in Remote Access before resetting or replacing this company. Nothing was deleted.")


async def test_an_item_file_imported_again_into_an_opened_copy_says_its_rows_are_already_in(real_client, real_engine):
    """The same rows add nothing and are named as already imported; a row that was changed comes in."""
    tok, _ = await _demo(real_client)
    rows = [{"sku": f"AGAIN-{i}", "name": f"Thing {i}", "sell_by": "piece", "quantity": "2"} for i in range(2)]

    async def send(token_, sent):
        body = {"rows": sent, "upsert": False, "idempotency_key": "again", "decisions": {}}
        seen = await real_client.post("/items/import/rows/preview", json=body, headers=auth(token_))
        assert seen.status_code == 200, seen.text
        r = await real_client.post("/items/import/rows", headers=auth(token_),
                                   json={**body, "preview_hash": seen.json()["preview_hash"]})
        assert r.status_code == 200, r.text
        return r.json()

    assert (await send(tok, rows))["created"] == 2
    preview = (await read(real_client, tok, await download(real_client, tok))).json()
    opened = await real_client.post("/company-backups/restore", json={
        "upload_token": preview["upload_token"], "mode": "settings",
        "plan_fingerprint": preview["plan_fingerprint"]}, headers=auth(tok))
    assert opened.status_code == 201, opened.text
    copy = opened.json()["access_token"]
    again = await send(copy, rows)
    assert again["created"] == 0 and len(again["errors"]) == 2, again
    assert all("This row was already imported into this company" in refusal_text(e) for e in again["errors"]), again
    assert (await send(copy, [{**rows[0], "name": "Another thing"}]))["created"] == 1


async def test_copy_of_another_company_opens_as_new_with_no_question(real_client, real_engine):
    tok, _ = await _demo(real_client)
    data = await download(real_client, tok)
    other = await owner(real_engine, "second@example.test", "Second")
    from company_backup_support import company
    theirs = await company(real_engine, other, "Beta Goods", "beta-marker")
    preview = await read(real_client, await token(real_engine, other, theirs), data, mode="new_company")
    assert preview.status_code == 200, preview.text
    assert preview.json()["replace"] is None


async def test_import_copy_into_populated_company(real_client, real_engine):
    tok, data = await _copy_then_more_work(real_client, real_engine)
    old = _cid(tok)
    before_docs = await _docs(real_engine, old)
    preview = (await read(real_client, tok, data)).json()
    r = await real_client.post("/company-backups/replace", json={
        "upload_token": preview["upload_token"], "mode": "settings",
        "plan_fingerprint": preview["plan_fingerprint"], "company_name": NAME}, headers=auth(tok))
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["outcome"] == "replaced" and done["company_name"] == NAME
    new = done["company_id"]
    assert new != old and (old, NAME) not in await _companies(real_engine)
    assert [n for _, n in await _companies(real_engine)] == [NAME]
    assert await _docs(real_engine, new) == before_docs - 2
    assert done["backup_created_at"] == manifest(data)["created_at"]

    # The backup taken first is kept with the company's backups.
    kept = await real_client.get("/company-backups/kept", headers=auth(done["access_token"]))
    assert kept.status_code == 200, kept.text
    [entry] = kept.json()["items"]
    assert entry["id"] == done["kept_backup_id"] and entry["company_name"] == NAME
    got = await real_client.get(f"/company-backups/kept/{entry['id']}/download", headers=auth(done["access_token"]))
    assert got.status_code == 200 and manifest(got.content)["company"]["id"] == old

    # Undo needs the same typed name, then restores the previous version in one step.
    wrong = await real_client.post(f"/company-backups/kept/{entry['id']}/replace", json={"company_name": "demo"},
                                   headers=auth(done["access_token"]))
    assert wrong.status_code == 422 and "Nothing was replaced." in refusal_text(wrong.json()["detail"])
    undone = await real_client.post(f"/company-backups/kept/{entry['id']}/replace", json={"company_name": NAME},
                                    headers=auth(done["access_token"]))
    assert undone.status_code == 200, undone.text
    assert [n for _, n in await _companies(real_engine)] == [NAME]
    assert await _docs(real_engine, undone.json()["company_id"]) == before_docs


async def test_replace_needs_the_typed_name_and_the_owner(real_client, real_engine):
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    preview = (await read(real_client, tok, data)).json()
    request = {"upload_token": preview["upload_token"], "mode": "settings",
               "plan_fingerprint": preview["plan_fingerprint"]}
    for typed in ("", "Demo trading", "Demo Trading "):
        r = await real_client.post("/company-backups/replace", json={**request, "company_name": typed},
                                   headers=auth(tok))
        assert r.status_code == 422, (typed, r.text)
        assert "Nothing was replaced." in refusal_text(r.json()["detail"])
    assert await _companies(real_engine) == [(cid, NAME)]

    # An admin of Demo Trading who owns a company of their own opens the copy from there.
    from company_backup_support import company
    admin = await owner(real_engine, "admin@example.test", "Admin")
    await member(real_engine, admin, uuid.UUID(cid), role="admin")
    own = await company(real_engine, admin, "Admin Books", "admin-marker")
    admin_tok = await token(real_engine, admin, own)
    theirs = (await read(real_client, admin_tok, data, mode="new_company")).json()
    assert theirs["replace"]["can_replace"] is False
    r = await real_client.post("/company-backups/replace", json={
        "upload_token": theirs["upload_token"], "mode": "new_company",
        "plan_fingerprint": theirs["plan_fingerprint"], "company_name": NAME}, headers=auth(admin_tok))
    assert r.status_code == 403, r.text
    assert refusal_text(r.json()["detail"]) == f"Only the owner of {NAME} can replace it."
    assert (cid, NAME) in await _companies(real_engine)


async def test_failed_backup_replaces_nothing(real_client, real_engine, monkeypatch):
    from celerp.services import company_backup as cb
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    preview = (await read(real_client, tok, data)).json()

    async def broken(*a, **k):
        raise cb.BackupError(409, "This company has an attachment file Celerp cannot read: x.png.")

    monkeypatch.setattr(cb, "export_company_snapshot", broken)
    r = await real_client.post("/company-backups/replace", json={
        "upload_token": preview["upload_token"], "mode": "settings",
        "plan_fingerprint": preview["plan_fingerprint"], "company_name": NAME}, headers=auth(tok))
    assert r.status_code == 409, r.text
    detail = refusal_text(r.json()["detail"])
    assert "could not back up" in detail and "x.png" in detail and "Nothing was replaced." in detail
    assert await _companies(real_engine) == [(cid, NAME)]


async def test_a_copy_of_an_opened_copy_is_the_same_company(real_client, real_engine):
    """A company opened from a copy keeps the original's lineage, never its company id, so
    the copy it sends back is recognised where the original lives."""
    tok, _ = await _demo(real_client)
    data = await download(real_client, tok)
    preview = (await read(real_client, tok, data)).json()
    opened = await real_client.post("/company-backups/restore", json={
        "upload_token": preview["upload_token"], "mode": "settings",
        "plan_fingerprint": preview["plan_fingerprint"]}, headers=auth(tok))
    assert opened.status_code == 201, opened.text
    back = await download(real_client, opened.json()["access_token"])
    assert manifest(back)["company"]["lineage_id"] == manifest(data)["company"]["lineage_id"] != _cid(tok)
    again = await read(real_client, tok, back)
    assert again.status_code == 200, again.text
    replace = again.json()["replace"]
    assert replace["company_id"] in (_cid(tok), _cid(opened.json()["access_token"]))


# ── Changes made while the backup is kept; the follow-up after the replace commits ──

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


def _replace_request(preview: dict) -> dict:
    return {"upload_token": preview["upload_token"], "mode": "settings",
            "plan_fingerprint": preview["plan_fingerprint"], "company_name": NAME}


async def _with_photo(client, tok: str) -> str:
    """Store a photo for the company and link it from a location; its URL."""
    from celerp.services import attachments
    url = await attachments.store_company_file(_cid(tok), f"{uuid.uuid4().hex}.png", _PNG)
    r = await client.post("/companies/me/locations", json={"name": "Shelf", "type": "warehouse", "address": {"photo": url}},
                          headers=auth(tok))
    assert r.status_code == 200, r.text
    return url


async def _locations(engine, company_id) -> list[str]:
    async with engine.connect() as conn:
        return sorted((await conn.execute(text("SELECT name FROM locations WHERE company_id = :c"),
                                          {"c": uuid.UUID(str(company_id))})).scalars())


async def test_a_missing_file_stops_neither_the_replace_nor_its_undo(real_client, real_engine, _data_dir):
    """The books come in and go back whole; the file that is gone is listed each time."""
    tok, _ = await _demo(real_client)
    old = _cid(tok)
    url = await _with_photo(real_client, tok)
    name = url.rpartition("/")[2]
    data = await download(real_client, tok)
    docs = await _docs(real_engine, old)
    [stored] = _data_dir.rglob(name)
    stored.unlink()
    parts = members(data)
    del parts[f"attachments/{name}"]
    preview = (await read(real_client, tok, rezip(parts))).json()
    assert [f["name"] for f in preview["missing_files"]] == [name]
    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))
    assert r.status_code == 200, r.text
    done = r.json()
    assert await _docs(real_engine, done["company_id"]) == docs
    headers = auth(done["access_token"])
    [entry] = (await real_client.get("/company-backups/kept", headers=headers)).json()["items"]
    assert [f["name"] for f in entry["missing_files"]] == [name]
    undone = await real_client.post(f"/company-backups/kept/{entry['id']}/replace", json={"company_name": NAME},
                                    headers=headers)
    assert undone.status_code == 200, undone.text
    assert await _docs(real_engine, undone.json()["company_id"]) == docs
    async with real_engine.connect() as conn:
        settings = (await conn.execute(text("SELECT settings FROM companies"))).scalar_one()
    assert settings["restored_backup"]["missing_files"] == [{"name": name, "record": ""}]


@pytest.mark.parametrize("change", ["location", "other_table", "attachment"])
async def test_a_change_made_after_the_backup_is_kept_stops_the_replace(real_client, real_engine, _data_dir,
                                                                       monkeypatch, change):
    """Whatever lands between the backup kept of the company and the replace's lock (a new
    location, an edited record of another table, an attachment file rewritten) is never
    deleted without being in the kept backup: the replace stops and nothing is replaced."""
    from celerp.services import attachments
    from celerp.services import company_backup as cb
    tok, contacts = await _demo(real_client)
    cid = _cid(tok)
    url = await _with_photo(real_client, tok)
    data = await download(real_client, tok)
    preview = (await read(real_client, tok, data)).json()
    keep = cb._keep_backup

    async def keep_then_change(company_id, name):
        kept = await keep(company_id, name)
        if change == "location":
            r = await real_client.post("/companies/me/locations", json={"name": "Back room", "type": "warehouse"},
                                       headers=auth(tok))
            assert r.status_code == 200, r.text
        elif change == "other_table":
            with mutation_observer.another_client():
                async with real_engine.begin() as conn:
                    await conn.execute(text(
                        "UPDATE projections SET state = CAST(CAST(state AS jsonb) || '{\"name\": \"Renamed\"}' "
                        "AS json) WHERE company_id = :c AND entity_id = (SELECT min(entity_id) FROM projections "
                        "WHERE company_id = :c AND entity_type = 'item')"), {"c": uuid.UUID(cid)})
        else:
            name = attachments.company_file_name(cid, url)
            (_data_dir / "static" / "attachments" / cid / name).write_bytes(_PNG + b"rewritten")
        return kept

    monkeypatch.setattr(cb, "_keep_backup", keep_then_change)
    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "changed" and "Nothing was replaced." in refusal_text(r.json()["detail"])
    assert await _companies(real_engine) == [(cid, NAME)]
    assert ("Back room" in await _locations(real_engine, cid)) is (change == "location")
    assert await cb.kept_backups(cid) == []


async def test_records_checked_for_the_replace_cannot_change_until_it_commits(real_client, real_engine, _data_dir,
                                                                              monkeypatch):
    """Once the replace has compared the company with its kept backup, an edit of one of
    its records waits for the replace instead of being deleted unseen."""
    from sqlalchemy.exc import DBAPIError

    from celerp.services import company_backup as cb
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    preview = (await read(real_client, tok, data)).json()
    reset = cb._reset_replaced
    edits: list[str] = []

    async def edit():
        async with real_engine.connect() as conn:
            await conn.execute(text("SET lock_timeout = '300ms'"))
            try:
                await conn.execute(text(
                    "UPDATE projections SET version = version + 1 WHERE company_id = :c AND entity_id = "
                    "(SELECT min(entity_id) FROM projections WHERE company_id = :c AND entity_type = 'item')"),
                    {"c": uuid.UUID(cid)})
                edits.append("committed")
            except DBAPIError:
                edits.append("waited")
            await conn.rollback()

    async def edit_then_reset(session, company, *args):
        # The edit is another request's, so it runs in a task of its own.
        await asyncio.create_task(edit())
        return await reset(session, company, *args)

    monkeypatch.setattr(cb, "_reset_replaced", edit_then_reset)
    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))
    assert r.status_code == 200, r.text
    assert edits == ["waited"]


@pytest.mark.parametrize("step", ["settle", "load_set", "landing"])
async def test_a_failure_after_the_replace_committed_keeps_the_backup(real_client, real_engine, _data_dir,
                                                                      monkeypatch, step):
    """The replace committed, then a follow-up step failed: the company is replaced, the
    backup kept of it stays in Saved copies, the owner is told so, and trying again
    finishes the follow-up and opens the new company."""
    from celerp.modules import registry
    from celerp.services import attachments
    from celerp.services import company_backup as cb
    tok, data = await _copy_then_more_work(real_client, real_engine)
    old = _cid(tok)
    await _with_photo(real_client, tok)
    data = await download(real_client, tok)
    preview = (await read(real_client, tok, data)).json()
    broken = {"settle": (cb, "_settle_replaced"), "load_set": (cb, "commit_with_load_set"),
              "landing": (attachments, "clear_landing")}[step]
    real = getattr(*broken)
    calls: list[int] = []

    def fail_once(*a, **k):
        if not calls:
            calls.append(1)
            raise RuntimeError("follow-up failed")
        return real(*a, **k)

    monkeypatch.setattr(*broken, fail_once)
    finished: list[int] = []
    load_set = registry.commit_with_load_set

    async def counted(session, *, activated):
        finished.append(1)
        return await load_set(session, activated=activated)

    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))
    assert r.status_code == 500, r.text
    assert r.json()["code"] == "replaced_unfinished"
    assert "Saved copies" in refusal_text(r.json()["detail"]) and "Nothing was replaced" not in refusal_text(r.json()["detail"])
    [(new, name)] = await _companies(real_engine)
    assert new != old and name == NAME
    [kept] = await cb.kept_backups(new)
    assert kept["company_name"] == NAME

    monkeypatch.setattr(cb, "commit_with_load_set", counted)
    assert _cid(r.json()["access_token"]) == new  # the owner is switched to the replaced company
    again = await real_client.post("/company-backups/replace", json=_replace_request(preview),
                                   headers=auth(r.json()["access_token"]))
    assert again.status_code == 200, again.text
    assert again.json()["company_id"] == new and finished
    assert attachments.landing_companies() == []
    assert [k["id"] for k in await cb.kept_backups(new)] == [kept["id"]]


async def test_a_cancellation_after_the_replace_committed_keeps_the_backup(real_client, real_engine, _data_dir,
                                                                          monkeypatch):
    from celerp.services import company_backup as cb
    tok, data = await _copy_then_more_work(real_client, real_engine)
    old = _cid(tok)
    preview = (await read(real_client, tok, data)).json()
    from jose import jwt

    from celerp.services import company_backup_files as files
    user_id = jwt.get_unverified_claims(tok)["sub"]
    stage = files.stage_path(user_id, preview["upload_token"])

    async def cancelled(session, *, activated):
        raise asyncio.CancelledError

    monkeypatch.setattr(cb, "commit_with_load_set", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await cb.replace_company(stage, mode="settings", user_id=user_id, current_company_id=old,
                                 plan_fingerprint=preview["plan_fingerprint"], typed_name=NAME)
    [(new, _)] = await _companies(real_engine)
    assert new != old
    [kept] = await cb.kept_backups(new)
    assert kept["company_name"] == NAME


# -- a replace meets a person editing an item of the company, on real connections -------

async def _first_item(engine, company_id) -> str:
    async with engine.connect() as conn:
        return (await conn.execute(text(
            "SELECT min(entity_id) FROM projections WHERE company_id = :c AND entity_type = 'item'"),
            {"c": uuid.UUID(str(company_id))})).scalar_one()


async def _item_name(engine, company_id, item) -> str | None:
    async with engine.connect() as conn:
        return (await conn.execute(text(
            "SELECT CAST(state AS jsonb) ->> 'name' FROM projections WHERE company_id = :c AND entity_id = :e"),
            {"c": uuid.UUID(str(company_id)), "e": item})).scalar_one_or_none()


async def _edit_behind_a_replace(real_client, real_engine, monkeypatch, *, hold_s: float):
    """A replace holds the company for deletion for *hold_s* seconds after a person's item
    edit sent meanwhile starts waiting for it; the replace's response, the edit's, the
    item's name in the copy and the replaced company's id."""
    from celerp.services import company_backup as cb
    from test_import_preflight_invariants import _until_blocked_or_done
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    item = await _first_item(real_engine, cid)
    name = await _item_name(real_engine, cid, item)
    preview = (await read(real_client, tok, data)).json()
    entered, go = asyncio.Event(), asyncio.Event()
    hold = cb.lock_company_for_deletion

    async def paused(session, company_id):
        held = await hold(session, company_id)
        entered.set()
        await go.wait()
        return held

    monkeypatch.setattr(cb, "lock_company_for_deletion", paused)
    replace = asyncio.create_task(
        real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok)))
    await asyncio.wait_for(entered.wait(), timeout=10)
    edit = asyncio.create_task(real_client.patch(
        f"/items/{item}", json={"fields_changed": {"name": {"old": name, "new": "Edited meanwhile"}}},
        headers=auth(tok)))
    await _until_blocked_or_done(real_engine, edit)
    assert not edit.done(), edit.result().text
    await asyncio.sleep(hold_s)
    go.set()
    replaced, edited = await asyncio.wait_for(asyncio.gather(replace, edit), timeout=60)
    return replaced, edited, (item, name), cid


async def test_an_item_edit_waiting_for_a_replace_writes_nothing_into_the_replaced_company(
        real_client, real_engine, _data_dir, monkeypatch):
    """The replace holds the company for deletion; a person's item edit sent meanwhile waits
    for it, then is refused with the company gone, and the new company holds the item as the
    copy has it. The edit waits with no lock timeout here, so how long the replace takes
    (a loaded machine) never decides the outcome; the timeout has its own test below."""
    from celerp.db import get_session
    from celerp.main import app
    waited = app.dependency_overrides[get_session]

    async def unbounded():
        async for session in waited():
            await session.execute(text("SET lock_timeout = 0"))
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, unbounded)
    replaced, edited, (item, name), cid = await _edit_behind_a_replace(
        real_client, real_engine, monkeypatch, hold_s=0)
    assert replaced.status_code == 200, replaced.text
    assert edited.status_code == 403 and "nothing was saved" in refusal_text(edited.json()["detail"]), edited.text
    [(new, _)] = await _companies(real_engine)
    assert new != cid
    assert await _item_name(real_engine, new, item) == name


async def test_an_item_edit_waiting_past_the_lock_timeout_is_refused_as_busy(
        real_client, real_engine, _data_dir, monkeypatch):
    """A replace that holds the company longer than the request lock timeout (a large
    company) refuses a person's item edit sent meanwhile as busy, to try again, never a
    server error, and the edit writes nothing into the new company."""
    from celerp.db import _REQUEST_LOCK_TIMEOUT_MS
    replaced, edited, (item, name), cid = await _edit_behind_a_replace(
        real_client, real_engine, monkeypatch, hold_s=int(_REQUEST_LOCK_TIMEOUT_MS) / 1000 + 1)
    assert edited.status_code == 409, edited.text
    assert edited.json()["detail"]["message_key"] == "modules.company_busy", edited.text
    assert replaced.status_code == 200, replaced.text
    [(new, _)] = await _companies(real_engine)
    assert new != cid
    assert await _item_name(real_engine, new, item) == name


async def test_a_replace_waiting_for_an_item_edit_replaces_nothing(
        real_client, real_engine, _data_dir, monkeypatch):
    """A person's item edit holds its locks; a replace started meanwhile keeps a backup
    without it, waits for the edit, sees the company changed and stops with nothing
    replaced. The edit stays and neither side is aborted."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    from celerp.services import company_backup as cb
    from celerp.services.company_lock import lock_projections
    from test_import_preflight_invariants import _until_blocked_or_done
    tok, data = await _copy_then_more_work(real_client, real_engine)
    cid = _cid(tok)
    item = await _first_item(real_engine, cid)
    preview = (await read(real_client, tok, data)).json()
    entered, go = asyncio.Event(), asyncio.Event()

    async def edit():
        async with AsyncSession(bind=real_engine) as s:
            row = (await lock_projections(s, uuid.UUID(cid), [item]))[item]
            entered.set()
            await go.wait()
            row.state = {**row.state, "name": "Edited first"}
            await s.commit()

    editing = asyncio.create_task(edit())
    await asyncio.wait_for(entered.wait(), timeout=10)
    replace = asyncio.create_task(
        real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok)))
    await _until_blocked_or_done(real_engine, replace)
    assert not replace.done(), replace.result().text
    go.set()
    _, replaced = await asyncio.wait_for(asyncio.gather(editing, replace), timeout=30)
    assert replaced.status_code == 409 and replaced.json()["code"] == "changed", replaced.text
    assert "Nothing was replaced." in refusal_text(replaced.json()["detail"])
    assert await _companies(real_engine) == [(cid, NAME)]
    assert await _item_name(real_engine, cid, item) == "Edited first"
    assert await cb.kept_backups(cid) == []


async def test_turning_a_module_on_while_the_company_is_replaced_waits_for_the_replace(real_client, real_engine,
                                                                                    monkeypatch):
    """A module is turned on for the company while its replace holds the company: the turn-on
    waits for the replace, never a deadlock or a server error, then is told the access it
    was saving under changed; the replace goes ahead."""
    from celerp.services import company_backup as cb
    tok, data = await _copy_then_more_work(real_client, real_engine)
    preview = (await read(real_client, tok, data)).json()
    held, release = asyncio.Event(), asyncio.Event()
    lock = cb.lock_company_for_deletion

    async def lock_then_hold(session, company_id):
        found = await lock(session, company_id)
        if not held.is_set():
            held.set()
            await release.wait()
        return found

    monkeypatch.setattr(cb, "lock_company_for_deletion", lock_then_hold)
    replacing = asyncio.create_task(real_client.post("/company-backups/replace", json=_replace_request(preview),
                                                     headers=auth(tok)))
    await asyncio.wait_for(held.wait(), 60)
    turning_on = asyncio.create_task(real_client.post("/companies/me/modules/celerp-docs/enable", headers=auth(tok)))
    for _ in range(400):
        async with real_engine.connect() as conn:
            if (await conn.execute(text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"))).scalar_one():
                break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("the turn-on never waited for the replace")
    release.set()
    replaced = await asyncio.wait_for(replacing, 60)
    turned_on = await asyncio.wait_for(turning_on, 60)
    assert replaced.status_code == 200, replaced.text
    assert turned_on.status_code == 403, turned_on.text
    assert "access to this company was changed" in refusal_text(turned_on.json()["detail"])
    assert [n for _, n in await _companies(real_engine)] == [NAME]


async def test_a_replace_puts_what_a_person_allocated_in_the_replaced_company_back_with_its_payment(
        real_client, real_engine, _data_dir):
    """A Stripe payment a person recorded on an invoice of the replaced company, and a refund
    a person applied there: the replace deletes the company as a reset does, so the payment is
    unmatched again and the refund waits again for it, never left pointing at a company gone."""
    tok, _contacts = await _demo(real_client)
    cid = _cid(tok)
    async with real_engine.begin() as conn:
        await conn.execute(text(
            "INSERT INTO unmatched_payments (reference, amount_minor, currency, former_company, "
            "recorded_company, recorded_document) VALUES ('pi_kept', 5000, 'USD', :c, :c, 'doc:x')"), {"c": cid})
        await conn.execute(text(
            "INSERT INTO unmatched_refunds (refund_id, cycle, transition, reference, amount_minor, currency, "
            "former_company, document, applied_company, applied_document, applications) "
            "VALUES ('re_kept', 1, 'applied', 'pi_kept', 1000, 'USD', :c, 'doc:x', :c, 'doc:x', 1)"), {"c": cid})
    data = await download(real_client, tok)
    preview = (await read(real_client, tok, data)).json()

    r = await real_client.post("/company-backups/replace", json=_replace_request(preview), headers=auth(tok))

    assert r.status_code == 200, r.text
    async with real_engine.connect() as conn:
        assert (await conn.execute(text(
            "SELECT recorded_company, recorded_document FROM unmatched_payments"))).all() == [(None, None)]
        assert (await conn.execute(text(
            "SELECT applied_company, applied_document, applications FROM unmatched_refunds"))).all() == [
            (None, None, 1)]
