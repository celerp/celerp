# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The UI TokenRefreshMiddleware must tell a dead session apart from a blip.

A refresh that comes back 401 means the credential is revoked or expired: there
is no session left, so the middleware converges to /login and clears the rejected
cookies instead of letting the route bounce on its own. A transient upstream
failure (5xx, connection error) is not a revoked session, so the request still
reaches the route with whatever access cookie it already had. The old middleware
swallowed both cases identically, which is the regression these guards pin.
"""
from __future__ import annotations

import httpx
import pytest

import ui.api_client as api


async def _drive_middleware(cookies: dict, refresh_impl, needs_refresh: bool = False) -> dict:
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
        if needs_refresh:
            with patch("ui.app._token_needs_refresh", lambda _t: True):
                await mw(scope, _receive, _send)
        else:
            await mw(scope, _receive, _send)
    return seen


def _location(start_message: dict) -> str:
    for key, val in start_message.get("headers", []):
        if key.lower() == b"location":
            return val.decode()
    return ""


@pytest.mark.asyncio
async def test_refresh_middleware_diverts_on_401_but_serves_on_transient():
    """The middleware discriminates by failure kind. A 401 short-circuits to
    /login?reason=expired with both cookies cleared (Case 1: no access token;
    Case 2: a present-but-stale token). A 5xx or connection error keeps serving
    the route with no divert and no cookie clearing, so a blip never logs anyone
    out. The old middleware swallowed all four, so the 401 legs are red at merge
    base while the transient legs pin that the divert stays narrow."""
    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME

    async def _reject(refresh_token: str):
        raise api.APIError(401, "refresh rejected")

    # 401, Case 1: no access token, refresh cookie present -> divert + clear.
    seen = await _drive_middleware({REFRESH_COOKIE_NAME: "dead-refresh"}, _reject)
    assert seen["downstream_ran"] is False
    assert seen["start"]["status"] == 302
    assert "reason=expired" in _location(seen["start"])
    blob = " ".join(seen["set_cookies"])
    assert "celerp_token=" in blob
    assert "celerp_refresh=" in blob

    # 401, Case 2: still-present access token past its sliding half-life -> divert.
    seen = await _drive_middleware(
        {COOKIE_NAME: "still.present.token", REFRESH_COOKIE_NAME: "dead-refresh"},
        _reject,
        needs_refresh=True,
    )
    assert seen["downstream_ran"] is False
    assert seen["start"]["status"] == 302
    assert "reason=expired" in _location(seen["start"])

    async def _five_hundred(refresh_token: str):
        raise api.APIError(503, "upstream unavailable")

    async def _connect_error(refresh_token: str):
        raise httpx.ConnectError("cannot reach api")

    for impl in (_five_hundred, _connect_error):
        # Transient, Case 1: no access token -> still serve, no cookies written.
        seen = await _drive_middleware({REFRESH_COOKIE_NAME: "some-refresh"}, impl)
        assert seen["downstream_ran"] is True
        assert seen["start"]["status"] == 200
        assert seen["set_cookies"] == []

        # Transient, Case 2: valid access token past half-life -> still serve.
        seen = await _drive_middleware(
            {COOKIE_NAME: "still.valid.token", REFRESH_COOKIE_NAME: "some-refresh"},
            impl,
            needs_refresh=True,
        )
        assert seen["downstream_ran"] is True
        assert seen["start"]["status"] == 200
        assert seen["set_cookies"] == []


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
    import time
    from unittest.mock import AsyncMock, patch

    from celerp.services.auth import AUTH_TOKEN_VERSION
    from jose import jwt
    from starlette.requests import Request
    from starlette.responses import Response

    from ui.app import COOKIE_NAME, REFRESH_COOKIE_NAME, TokenRefreshMiddleware, _401_redirect

    lapsed = jwt.encode({"sub": "u", "type": "access", "auth_ver": AUTH_TOKEN_VERSION,
                         "exp": int(time.time()) - 5}, "secret", algorithm="HS256")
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
