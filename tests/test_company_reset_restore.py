# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A login whose last company was reset restores a company backup instead of starting a
new company: it signs in with its email and password, previews the backup, and restores
it as its company."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from celerp.services.company_backup import RESTORE_RUNNING

from company_backup_support import company, download, owner, snapshot, start_company_read, token
from migration_support import OWNER_EMAIL, OWNER_PASSWORD, auth, count, real_client, real_engine  # noqa: F401
from test_company_backup_ui import (  # noqa: F401
    NOTHING_WRITTEN,
    _claims,
    _cookie,
    _follow,
    _hidden,
    _link,
    _page,
    _upload_and_preview,
    ui,
)
from test_company_reset import SOLO_EMAIL, SOLO_PASSWORD, _local_files
from ui.i18n import refusal_text, t
from ui.routes.company_backup import TICKET_COOKIE

pytestmark = pytest.mark.asyncio

RESTORE = "/company-backups/start-company/restore"
START_SIGN_IN = "/company-backups/start-company/sign-in"
START = "/setup/start-company"
BASE = "/setup/start-company/restore-backup"
NAME = "Harbor Goods Ltd"
HAS_COMPANY = t("auth.has_company", "en")
RESTORE_RUNNING = t(RESTORE_RUNNING, "en")


async def _reset_last_company(client, engine):
    """The owner's only company, backed up and then reset: returns (owner id, backup bytes)."""
    boss = await owner(engine)
    a = await company(engine, boss, NAME, "alpha")
    tok = await token(engine, boss, a)
    data = await download(client, tok)
    r = await client.post("/companies/me/reset", json={"company_name": NAME}, headers=auth(tok))
    assert r.status_code == 200, r.text
    assert await count(engine, "companies") == 0
    return boss, data


async def _read(client, data: bytes, email: str = OWNER_EMAIL, password: str = OWNER_PASSWORD):
    return await start_company_read(client, data, email, password)


def _confirm(preview, email: str = OWNER_EMAIL, password: str = OWNER_PASSWORD) -> dict:
    body = preview.json()
    return {"email": email, "password": password, "upload_token": body["upload_token"],
            "plan_fingerprint": body["plan_fingerprint"]}


async def _sign_in(ui, email: str = OWNER_EMAIL, password: str = OWNER_PASSWORD) -> None:
    """Sign the login with no company in on the restore page, as the browser keeps its ticket."""
    r = await ui.post(f"{BASE}/sign-in", data={"email": email, "password": password})
    assert r.status_code == 303 and r.headers["location"] == BASE, r.text
    ui.cookies.set(TICKET_COOKIE, _cookie(r, TICKET_COOKIE), path=BASE)


async def _companies(engine) -> list[tuple[str, str]]:
    async with engine.connect() as conn:
        return [(str(i), n) for i, n in (await conn.execute(text("SELECT id, name FROM companies"))).all()]


async def test_a_login_whose_last_company_was_reset_restores_its_backup(real_client, real_engine,
                                                                         monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    boss, data = await _reset_last_company(real_client, real_engine)

    preview = await _read(real_client, data)
    assert preview.status_code == 200, preview.text
    assert preview.json()["action"] == "create" and preview.json()["company_name"] == NAME
    assert await count(real_engine, "companies") == 0  # a preview writes nothing

    r = await real_client.post(RESTORE, json=_confirm(preview))

    assert r.status_code == 201, r.text
    [(cid, name)] = await _companies(real_engine)
    assert name == NAME and r.json()["company_id"] == cid
    assert await count(real_engine, "user_companies", "user_id = :u AND company_id = :c AND role = 'owner' "
                       "AND is_active", u=boss, c=cid) == 1
    me = await real_client.get("/companies/me", headers=auth(r.json()["access_token"]))
    assert me.status_code == 200 and me.json()["id"] == cid


async def test_wrong_credentials_restore_nothing(real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    preview = await _read(real_client, data)
    before = await snapshot(real_engine)

    bad_read = await _read(real_client, data, password="wrong-password")
    bad_restore = await real_client.post(RESTORE, json=_confirm(preview, password="wrong-password"))

    assert bad_read.status_code == 401 and refusal_text(bad_read.json()["detail"]) == t("auth.invalid_credentials", "en")
    assert bad_restore.status_code == 401 and refusal_text(bad_restore.json()["detail"]) == t("auth.invalid_credentials", "en")
    assert await count(real_engine, "companies") == 0
    assert {t: rows for t, rows in (await snapshot(real_engine)).items() if t not in ("user_auth_state",)} == \
        {t: rows for t, rows in before.items() if t not in ("user_auth_state",)}


async def test_a_password_reset_voids_an_upload_ticket_given_before_it(real_client, real_engine, monkeypatch,
                                                                         tmp_path):
    """A ticket is a sign-in: a password reset ends it like every other session, so whoever
    signed in with the old password can no longer upload."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from celerp.models.company import User
    from celerp.services.password_reset import reset_password

    _local_files(monkeypatch, tmp_path)
    boss, data = await _reset_last_company(real_client, real_engine)
    signed_in = await real_client.post(START_SIGN_IN, json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    ticket = {"X-Upload-Ticket": signed_in.json()["upload_ticket"]}
    assert (await real_client.get(START_SIGN_IN, headers=ticket)).status_code == 204

    async with AsyncSession(real_engine) as s:
        await reset_password(s, await s.get(User, boss), "a-new-password-9", method="terminal")
        await s.commit()

    assert (await real_client.get(START_SIGN_IN, headers=ticket)).status_code == 401
    r = await real_client.post("/company-backups/start-company/read", files={"file": ("harbor.celerp-company", data)},
                               headers=ticket)
    assert r.status_code == 401, r.text
    assert (await _read(real_client, data, password="a-new-password-9")).status_code == 200


async def test_a_password_reset_during_the_sign_in_gives_no_upload_ticket(real_client, real_engine, monkeypatch,
                                                                         tmp_path):
    """A password reset that lands after the sign-in checked the old password and before its
    ticket is given refuses the sign-in, as a reset during any other sign-in does: no ticket
    of the new session generation is given for the old password."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from celerp.models.company import User
    from celerp.routers import company_backup
    from celerp.services.password_reset import reset_password

    _local_files(monkeypatch, tmp_path)
    boss, data = await _reset_last_company(real_client, real_engine)
    checked = company_backup.companyless_login

    async def reset_once_checked(session, email, password, caller):
        user = await checked(session, email, password, caller)
        async with AsyncSession(real_engine) as s:
            await reset_password(s, await s.get(User, boss), "a-new-password-9", method="terminal")
            await s.commit()
        return user

    monkeypatch.setattr(company_backup, "companyless_login", reset_once_checked)
    signed_in = await real_client.post(START_SIGN_IN, json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    assert signed_in.status_code == 401, signed_in.text
    assert "upload_ticket" not in signed_in.json()
    monkeypatch.setattr(company_backup, "companyless_login", checked)
    assert (await _read(real_client, data, password="a-new-password-9")).status_code == 200


@pytest.mark.parametrize("claims", [{"sub": None}, {"sub": ""}, {"snonce": None}, {"snonce": ""}, {"snonce": 123},
                                    {"snonce": ["n"]}, {"exp": None}],
                         ids=["no-sub", "empty-sub", "no-snonce", "empty-snonce", "number-snonce", "list-snonce",
                              "no-expiry"])
async def test_a_signed_upload_ticket_without_its_login_or_session_is_refused(real_client, real_engine, monkeypatch,
                                                                              tmp_path, claims):
    """A ticket signed with the right key, version and type still names the login it was
    given to and that login's session nonce as text; without either it is no ticket, and
    the upload refuses it before reading the body."""
    from jose import jwt

    from celerp.config import settings
    from celerp.services.auth import upload_ticket_claims

    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    signed_in = await real_client.post(START_SIGN_IN, json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    good = upload_ticket_claims(signed_in.json()["upload_ticket"])
    forged = {k: v for k, v in {**good, **claims}.items() if v is not None}
    ticket = jwt.encode(forged, settings.jwt_secret, algorithm=settings.jwt_algorithm)

    await _refused_ticket(real_client, real_engine, ticket, data)


@pytest.mark.parametrize("kind", ["access", "refresh", "old-version", "other-key", "not-a-token"])
async def test_a_token_of_another_kind_is_refused_as_an_upload_ticket(real_client, real_engine, monkeypatch,
                                                                      tmp_path, kind):
    """Only an upload ticket opens the upload: an access or refresh token for the same login
    and session nonce, a ticket of another token version, one signed with another key and
    one that is no token at all are each refused before the body is read."""
    from jose import jwt

    from celerp.config import settings
    from celerp.credentials import create_access_token, create_refresh_token
    from celerp.services.auth import upload_ticket_claims

    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    signed_in = await real_client.post(START_SIGN_IN, json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD})
    good = upload_ticket_claims(signed_in.json()["upload_ticket"])
    sub, snonce, elsewhere = good["sub"], good["snonce"], "00000000-0000-0000-0000-000000000001"
    ticket = {
        "access": lambda: create_access_token(sub, elsewhere, "owner", snonce=snonce)[0],
        "refresh": lambda: create_refresh_token(sub, elsewhere, snonce=snonce),
        "old-version": lambda: jwt.encode({**good, "auth_ver": good["auth_ver"] - 1}, settings.jwt_secret,
                                          algorithm=settings.jwt_algorithm),
        "other-key": lambda: jwt.encode(good, settings.jwt_secret + "-other", algorithm=settings.jwt_algorithm),
        "not-a-token": lambda: "not-a-token",
    }[kind]()

    await _refused_ticket(real_client, real_engine, ticket, data)


async def _refused_ticket(real_client, real_engine, ticket: str, data: bytes) -> None:
    """*ticket* is no upload ticket: the claims reader gives nothing, the ticket check and
    the upload answer 401, and no company is made."""
    from celerp.services.auth import upload_ticket_claims

    assert upload_ticket_claims(ticket) is None
    assert (await real_client.get(START_SIGN_IN, headers={"X-Upload-Ticket": ticket})).status_code == 401
    r = await real_client.post("/company-backups/start-company/read", files={"file": ("harbor.celerp-company", data)},
                               headers={"X-Upload-Ticket": ticket})
    assert r.status_code == 401, r.text
    assert await count(real_engine, "companies") == 0


async def test_a_login_that_has_a_company_is_told_to_sign_in(real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    boss = await owner(real_engine)
    a = await company(real_engine, boss, NAME, "alpha")
    data = await download(real_client, await token(real_engine, boss, a))

    r = await _read(real_client, data)

    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == HAS_COMPANY
    assert await count(real_engine, "companies") == 1


async def test_a_company_started_after_the_preview_stops_the_restore(real_client, real_engine,
                                                                     monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    preview = await _read(real_client, data)
    started = await real_client.post("/auth/start-company", json={
        "email": OWNER_EMAIL, "password": OWNER_PASSWORD, "company_name": "Fresh Start Ltd"})
    assert started.status_code == 200, started.text

    r = await real_client.post(RESTORE, json=_confirm(preview))

    assert r.status_code == 409 and refusal_text(r.json()["detail"]) == HAS_COMPANY
    assert [n for _, n in await _companies(real_engine)] == ["Fresh Start Ltd"]


async def test_two_restores_at_once_make_one_company(real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    first, second = await _read(real_client, data), await _read(real_client, data)

    results = await asyncio.gather(real_client.post(RESTORE, json=_confirm(first)),
                                   real_client.post(RESTORE, json=_confirm(second)))

    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    # Refused while the first runs, or once it has made the company.
    [refusal] = [r.json()["detail"] for r in results if r.status_code == 409]
    assert refusal_text(refusal) in {t(RESTORE_RUNNING, "en"), HAS_COMPANY}, refusal
    assert [n for _, n in await _companies(real_engine)] == [NAME]


async def test_another_logins_upload_cannot_be_restored(real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    await owner(real_engine, SOLO_EMAIL, "Solo")
    preview = await _read(real_client, data)

    r = await real_client.post(RESTORE, json=_confirm(preview, SOLO_EMAIL, SOLO_PASSWORD))

    assert r.status_code == 409 and "Choose the file again" in refusal_text(r.json()["detail"])
    assert await count(real_engine, "companies") == 0


async def test_start_company_page_offers_restoring_a_backup(ui, real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    ui.cookies.clear()

    page = _page(await ui.get(START))
    assert _link(page, BASE, "Open a company copy")
    r = await ui.get(BASE)
    assert r.status_code == 200, r.text
    assert 'name="email"' in r.text and 'name="password"' in r.text and 'type="file"' not in r.text
    await _sign_in(ui)
    r = await ui.get(BASE)
    assert 'type="file"' in r.text and 'name="password"' not in r.text

    r = await _upload_and_preview(ui, BASE, data)
    preview = _page(r)
    assert NAME in preview and NOTHING_WRITTEN in preview
    assert 'name="password"' in preview and OWNER_PASSWORD not in preview
    assert await count(real_engine, "companies") == 0

    r = await ui.post(f"{BASE}/restore", data={**_hidden(preview), "email": OWNER_EMAIL,
                                                "password": OWNER_PASSWORD})
    assert r.status_code == 303, r.text
    [(cid, _)] = await _companies(real_engine)
    assert _claims(_cookie(r, "celerp_token"))["company_id"] == cid
    assert NAME in _page(await _follow(ui, r))


async def test_a_ticket_that_ran_out_after_the_preview_still_restores(ui, real_client, real_engine, monkeypatch,
                                                                        tmp_path):
    """The restore asks for the password again, so a sign-in that ran out while the preview
    was open does not send the login back to upload the copy again."""
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    ui.cookies.clear()
    await _sign_in(ui)
    preview = _page(await _upload_and_preview(ui, BASE, data))
    ui.cookies.delete(TICKET_COOKIE, path=BASE)

    wrong = await ui.post(f"{BASE}/restore", data={**_hidden(preview), "email": OWNER_EMAIL,
                                                    "password": "wrong-password"})
    assert wrong.status_code == 200 and t("auth.invalid_credentials", "en") in _page(wrong)
    assert await count(real_engine, "companies") == 0
    r = await ui.post(f"{BASE}/restore", data={**_hidden(preview), "email": OWNER_EMAIL,
                                                "password": OWNER_PASSWORD})
    assert r.status_code == 303, r.text
    [(cid, _)] = await _companies(real_engine)
    assert _claims(_cookie(r, "celerp_token"))["company_id"] == cid


async def test_start_company_restore_shows_errors_on_the_page(ui, real_client, real_engine, monkeypatch, tmp_path):
    _local_files(monkeypatch, tmp_path)
    _, data = await _reset_last_company(real_client, real_engine)
    ui.cookies.clear()

    r = await ui.post(f"{BASE}/sign-in", data={"email": OWNER_EMAIL, "password": "wrong-password"})
    assert r.status_code == 200 and t("auth.invalid_credentials", "en") in _page(r)
    r = await ui.post(f"{BASE}/read", files={"file": ("harbor.celerp-company", data, "application/octet-stream")})
    assert r.status_code == 200 and 'action="/setup/start-company/restore-backup/sign-in"' in r.text

    await _sign_in(ui)
    r = await _upload_and_preview(ui, BASE, data)
    r = await ui.post(f"{BASE}/restore", data={**_hidden(_page(r)), "email": OWNER_EMAIL,
                                                "password": "wrong-password"})
    assert r.status_code == 200 and t("auth.invalid_credentials", "en") in _page(r)
    assert 'name="password"' in _page(r)  # corrected on the preview, the upload kept
    assert await count(real_engine, "companies") == 0
