# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The UI TokenRefreshMiddleware must tell a dead session apart from a blip.

A refresh that comes back 401 means the credential is revoked or expired: there
is no session left, so the middleware converges to /login and clears the rejected
cookies instead of letting the route bounce on its own. A transient upstream
failure (5xx, timeout, connection error) is not a revoked session: the route runs
on an access token that still works, and without one the answer is "try again",
with the cookies left alone.
"""
from __future__ import annotations

import httpx
import pytest

import ui.api_client as api


async def _drive_middleware(cookies: dict, refresh_impl) -> dict:
    """Run TokenRefreshMiddleware over a stub downstream app and report what the
    middleware emitted: whether the route ran, the response start message, and any
    Set-Cookie headers it wrote."""
    from unittest.mock import patch

    from ui.app import TokenRefreshMiddleware

    seen: dict = {"downstream_ran": False, "start": None, "set_cookies": []}

    async def _downstream(scope, receive, send):
        seen["downstream_ran"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = TokenRefreshMiddleware(_downstream)
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/dashboard",
        "headers": [(b"cookie", cookie_header)] if cookie_header else [],
        "query_string": b"",
    }

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message):
        if message["type"] == "http.response.start":
            seen["start"] = message
            for key, val in message.get("headers", []):
                if key.lower() == b"set-cookie":
                    seen["set_cookies"].append(val.decode())

    with patch.object(api, "refresh_access_token", refresh_impl):
        await mw(scope, _receive, _send)
    return seen


def _location(start_message: dict) -> str:
    for key, val in start_message.get("headers", []):
        if key.lower() == b"location":
            return val.decode()
    return ""


def _access_token(expires_in: int) -> str:
    import time

    from celerp.services.auth import AUTH_TOKEN_VERSION
    from jose import jwt

    return jwt.encode({"sub": "u", "type": "access", "auth_ver": AUTH_TOKEN_VERSION,
                       "exp": int(time.time()) + expires_in}, "secret", algorithm="HS256")


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [None, "still.present.token"])
async def test_a_refused_refresh_ends_the_session(access):
    """A 401 on the refresh diverts to /login?reason=expired with both cookies cleared,
    with or without an access token."""
    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME

    async def _reject(refresh_token: str):
        raise api.APIError(401, "refresh rejected")

    held = {COOKIE_NAME: access} if access else {}
    seen = await _drive_middleware({**held, REFRESH_COOKIE_NAME: "dead-refresh"}, _reject)
    assert seen["downstream_ran"] is False
    assert seen["start"]["status"] == 302
    assert "reason=expired" in _location(seen["start"])
    blob = " ".join(seen["set_cookies"])
    assert "celerp_token=" in blob
    assert "celerp_refresh=" in blob


TRANSIENT = [
    pytest.param(api.APIError(503, "upstream unavailable"), id="5xx"),
    pytest.param(httpx.ConnectError("cannot reach api"), id="connection-error"),
    pytest.param(httpx.ReadTimeout("slow"), id="timeout"),
]


def _failing(failure: Exception):
    async def _refresh(refresh_token: str):
        raise failure
    return _refresh


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", TRANSIENT)
async def test_a_working_access_token_is_served_when_the_refresh_cannot_be_reached(failure):
    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME

    seen = await _drive_middleware(
        {COOKIE_NAME: _access_token(60), REFRESH_COOKIE_NAME: "some-refresh"}, _failing(failure))
    assert seen["downstream_ran"] is True
    assert seen["start"]["status"] == 200
    assert seen["set_cookies"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["no-access", "lapsed-access", "unreadable-access"])
@pytest.mark.parametrize("failure", TRANSIENT)
async def test_an_unreachable_refresh_asks_to_try_again(failure, held):
    """Nobody is signed out because Celerp is slow or restarting: the page says so at its
    own address, and the cookies stay for the next try."""
    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME

    access = {"no-access": {}, "lapsed-access": {COOKIE_NAME: _access_token(-5)},
              "unreadable-access": {COOKIE_NAME: "not.a.token"}}[held]
    seen = await _drive_middleware({**access, REFRESH_COOKIE_NAME: "some-refresh"}, _failing(failure))
    assert seen["start"]["status"] == 503
    assert seen["downstream_ran"] is False
    assert seen["set_cookies"] == []


@pytest.mark.parametrize("method,path", [("GET", "/dashboard?tab=2"), ("POST", "/docs/doc:INV-1/lines")])
def test_the_unreachable_answer_keeps_the_page_and_what_was_typed(method, path):
    """A full page offers the same request again; an in-page request gets only the message,
    which the shell shows without replacing anything."""
    import html
    from unittest.mock import patch

    from starlette.testclient import TestClient

    from ui.app import REFRESH_COOKIE_NAME, app
    from ui.i18n import t

    client = TestClient(app, follow_redirects=False, cookies={REFRESH_COOKIE_NAME: "some-refresh"})
    with patch.object(api, "refresh_access_token", _failing(httpx.ConnectError("down"))):
        page = client.request(method, path)
        inline = client.request(method, path, headers={"HX-Request": "true"})
    for r in (page, inline):
        assert r.status_code == 503
        assert "set-cookie" not in r.headers
        assert "location" not in r.headers and "hx-redirect" not in r.headers
    assert t("api.unreachable") in html.unescape(page.text)
    assert "location.reload()" in page.text
    assert inline.headers["content-type"].startswith("text/plain")
    assert inline.text == t("api.unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_refresh,cookies", [
    (True, {"celerp_token": "old-access", "celerp_refresh": "old-refresh"}),
    (False, {"celerp_refresh": "old-refresh"}),
])
async def test_route_minted_session_wins_over_sliding_refresh(needs_refresh, cookies):
    """A route that opens another session (company switch, a restored company, login)
    sets its own cookies. The sliding refresh of the old session must not add its own
    after them: a browser keeps the last cookie of a name, so the request would land
    back in the old company. RED before the change: the refresh's cookies came last."""
    from unittest.mock import AsyncMock, patch

    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME, TokenRefreshMiddleware

    async def _route(scope, receive, send):
        await send({"type": "http.response.start", "status": 303, "headers": [
            (b"set-cookie", f"{COOKIE_NAME}=route-access; Path=/".encode()),
            (b"set-cookie", f"{REFRESH_COOKIE_NAME}=route-refresh; Path=/".encode())]})
        await send({"type": "http.response.body", "body": b""})

    sent: list[str] = []

    async def _send(message):
        if message["type"] == "http.response.start":
            sent.extend(v.decode() for k, v in message["headers"] if k.lower() == b"set-cookie")

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/settings/restore-backup/restore", "query_string": b"",
             "headers": [(b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode())]}
    refresh = AsyncMock(return_value=("old-company-access", "old-company-refresh"))
    with patch.object(api, "refresh_access_token", refresh), \
            patch("ui.app._token_needs_refresh", lambda _t: needs_refresh):
        await TokenRefreshMiddleware(_route)(scope, _receive, _send)

    refresh.assert_awaited_once()
    last = {c.split("=", 1)[0]: c.split("=", 1)[1].split(";", 1)[0] for c in sent}
    assert last == {COOKIE_NAME: "route-access", REFRESH_COOKIE_NAME: "route-refresh"}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["lapsed-access", "no-access"])
async def test_the_request_that_renews_a_session_runs_on_the_renewed_one(held):
    """The access token can lapse while its cookie is still sent. The page that renews the
    session reads the renewed token, so the API accepts it and the person stays signed in
    with the new cookies. Every other cookie reaches the page exactly as it was sent."""
    from unittest.mock import AsyncMock, patch

    from starlette.requests import Request
    from starlette.responses import Response

    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME, TokenRefreshMiddleware, _401_redirect

    lapsed = _access_token(-5)
    seen: dict = {}

    async def _route(scope, receive, send):
        request = Request(scope, receive)
        seen["cookies"], seen["header"] = request.cookies, request.headers["cookie"]
        ok = request.cookies.get(COOKIE_NAME) == "new-access"
        await (Response("page") if ok else _401_redirect("Token expired", request))(scope, receive, send)

    sent: list[dict] = []

    async def _send(message):
        sent.append(message)

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    others = 'celerp_lang=th; prefs="a\\073 b"'
    access = f"{COOKIE_NAME}={lapsed}; " if held == "lapsed-access" else ""
    scope = {"type": "http", "method": "GET", "path": "/dashboard", "query_string": b"",
             "headers": [(b"cookie", f"{access}{REFRESH_COOKIE_NAME}=old-refresh; {others}".encode())]}
    with patch.object(api, "refresh_access_token", AsyncMock(return_value=("new-access", "new-refresh"))):
        await TokenRefreshMiddleware(_route)(scope, _receive, _send)

    assert sent[0]["status"] == 200, _location(sent[0])
    assert seen["cookies"][REFRESH_COOKIE_NAME] == "new-refresh"
    assert others in seen["header"]
    cookies = [v.decode().split(";", 1)[0] for k, v in sent[0]["headers"] if k == b"set-cookie"]
    assert cookies == [f"{COOKIE_NAME}=new-access", f"{REFRESH_COOKIE_NAME}=new-refresh"]
