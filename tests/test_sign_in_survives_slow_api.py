# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Nobody is signed out because Celerp is slow or restarting.

Only the API's own 401 on the session a browser holds ends a sign-in. An error answer,
a timeout or a refused connection leaves the cookies and the page where they were.
"""
from __future__ import annotations

import html
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import ui.api_client as api
from test_helpers import make_test_token
from ui.api_client import APIError
from ui.config import COOKIE_NAME, REFRESH_COOKIE_NAME
from ui.i18n import t

NEXT = "/login?next=%2Fdocs%3Fpage%3D2"


def _open_login(cookies: dict, company, refresh=None, url: str = NEXT):
    from ui.app import app
    client = TestClient(app, follow_redirects=False, cookies=cookies)
    with patch("ui.routes.auth.api_get_company", AsyncMock(side_effect=[company])), \
            patch.object(api, "refresh_access_token", AsyncMock(side_effect=[refresh])), \
            patch("ui.routes.auth.bootstrap_status", AsyncMock(return_value=True)):
        return client.get(url)


def _held(access: bool = True) -> dict:
    return {**({COOKIE_NAME: make_test_token()} if access else {}), REFRESH_COOKIE_NAME: "some-refresh"}


@pytest.mark.parametrize("cookies,company,refresh", [
    (_held(), APIError(503, "not ready"), None),
    (_held(), APIError(504, "timed out"), None),
    (_held(), APIError(401, "Token expired"), APIError(503, "not ready")),
    (_held(access=False), None, APIError(504, "timed out")),
], ids=["error", "timeout", "lapsed-then-error", "refresh-only-timeout"])
def test_the_sign_in_page_keeps_a_session_it_could_not_check(cookies, company, refresh):
    r = _open_login(cookies, company, refresh)
    assert "set-cookie" not in r.headers
    page = html.unescape(r.text)
    assert t("page.api_unavailable") in page
    assert f'href="{NEXT}"' in page, "Retry must go on to the page the person was opening"


def test_a_refusal_that_is_not_about_the_session_keeps_the_cookies():
    with patch("ui.routes.auth._staged_run_redirect", AsyncMock(return_value=None)):
        r = _open_login(_held(), APIError(403, "no access"))
    assert r.status_code == 200 and "set-cookie" not in r.headers


@pytest.mark.parametrize("access", [True, False])
def test_the_sign_in_page_renews_a_lapsed_session(access):
    r = _open_login(_held(access), APIError(401, "Token expired"), ("new-access", "new-refresh"))
    assert (r.status_code, r.headers["location"]) == (302, "/docs?page=2")
    assert (r.cookies[COOKIE_NAME], r.cookies[REFRESH_COOKIE_NAME]) == ("new-access", "new-refresh")


@pytest.mark.parametrize("access", [True, False])
def test_a_refused_session_is_cleared_on_the_sign_in_page(access):
    r = _open_login(_held(access), APIError(401, "revoked"), APIError(401, "revoked"))
    assert r.status_code == 200 and 'action="/login"' in r.text
    cleared = [c for c in r.headers.get_list("set-cookie") if "Max-Age=0" in c]
    assert {c.split("=", 1)[0] for c in cleared} == {COOKIE_NAME, REFRESH_COOKIE_NAME}


# Signing out is what /logout is for, and /events/stream never ends its answer.
_NOT_SWEPT = {"/logout", "/events/stream"}


def _requests() -> list[tuple[str, str, dict]]:
    """Every page and fragment the app opens without an id in its address, and one document line save."""
    from ui.app import app
    paths = {r.path for r in app.routes
             if "{" not in getattr(r, "path", "{") and "GET" in (getattr(r, "methods", None) or ())}
    assert {"/dashboard", "/docs", "/login"} <= paths
    return [("GET", p, {}) for p in sorted(paths - _NOT_SWEPT)] + [
        ("POST", "/docs/doc:INV-1/lines", {"json": {"line_items": [{"description": "Ring", "quantity": 1}]}})]


def _lapsed_token() -> str:
    """An access token whose time ran out while the browser still sends its cookie."""
    import time

    from jose import jwt

    from celerp.services.auth import AUTH_TOKEN_VERSION
    return jwt.encode({"sub": "u", "role": "owner", "type": "access", "auth_ver": AUTH_TOKEN_VERSION,
                       "exp": int(time.time()) - 5}, "secret", algorithm="HS256")


def _sweep(cookies: dict, refresh) -> list[tuple[str, str, object]]:
    """Send every request with *cookies* to the app, over an API that accepts only the renewed
    access token and answers a renewal with *refresh*. Returns (method, path, response)."""
    import httpx

    from ui.app import app

    renewed = make_test_token()

    async def _api(_transport, request):
        if request.url.path == "/auth/token/refresh":
            if isinstance(refresh, Exception):
                raise refresh
            body = {"access_token": renewed, "refresh_token": "new-refresh"} if refresh == 200 else {"detail": "no"}
            return httpx.Response(refresh, json=body, request=request)
        if request.url.path == "/auth/bootstrap-status":
            return httpx.Response(200, json={"bootstrapped": True}, request=request)
        if request.headers.get("authorization") == f"Bearer {renewed}":
            return httpx.Response(200, json={}, request=request)
        return httpx.Response(401, json={"detail": "Token expired"}, request=request)

    answers = []
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _api), \
            patch.object(api._SharedTransport, "handle_async_request", _api):
        for method, path, kwargs in _requests():
            client = TestClient(app, follow_redirects=False, cookies=cookies, raise_server_exceptions=False)
            answers.append((method, path, client.request(method, path, **kwargs)))
    return answers


def _cleared(r) -> set[str]:
    return {c.split("=", 1)[0] for c in r.headers.get_list("set-cookie")
            if "max-age=0" in c.lower()} & {COOKIE_NAME, REFRESH_COOKIE_NAME}


def _sent_to_sign_in(r) -> bool:
    return (r.headers.get("location") or r.headers.get("hx-redirect") or "").split("?", 1)[0] == "/login"


def _held_cookies(held: str) -> dict:
    # A renewal is shared for a moment by requests holding the same refresh token, so each sweep has its own.
    return {**({COOKIE_NAME: _lapsed_token()} if held == "lapsed" else {}), REFRESH_COOKIE_NAME: uuid.uuid4().hex}


@pytest.mark.parametrize("held", ["lapsed", "refresh-only"])
@pytest.mark.parametrize("renewal", ["503", "refused-connection", "renewed"])
def test_no_request_signs_a_person_out_while_the_session_is_good(held, renewal):
    import httpx

    from ui.app import _is_public
    refresh = {"503": 503, "refused-connection": httpx.ConnectError("down"), "renewed": 200}[renewal]
    answers = _sweep(_held_cookies(held), refresh)
    # The first-run pages and the address of the sign-in form lead to /login, which checks the
    # session the browser holds and goes on with it.
    to_login = {p for _, p, _ in answers if _is_public(p)} | {"/login-force"}
    out = [(m, p, r.status_code) for m, p, r in answers
           if _cleared(r) or (_sent_to_sign_in(r) and p not in to_login)]
    assert not out, f"{len(out)} requests signed the person out: {out[:10]}"
    # A page this API's empty answers break is a 500, written outside the renewal; the browser
    # keeps the cookies it has, which still renew.
    wrong = [(m, p, r.status_code) for m, p, r in answers if not _is_public(p) and (
        r.status_code != 500 and r.cookies.get(REFRESH_COOKIE_NAME) != "new-refresh"
        if renewal == "renewed" else r.status_code != 503)]
    assert not wrong, f"{len(wrong)} requests did not renew or ask to try again: {wrong[:10]}"


@pytest.mark.parametrize("held", ["lapsed", "refresh-only"])
def test_a_refused_session_is_signed_out_at_once(held):
    from ui.app import _is_public
    kept = [(m, p, r.status_code) for m, p, r in _sweep(_held_cookies(held), 401) if not _is_public(p)
            and not (_sent_to_sign_in(r) and _cleared(r) == {COOKIE_NAME, REFRESH_COOKIE_NAME})]
    assert not kept, f"{len(kept)} requests kept a refused session: {kept[:10]}"
