# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Nobody is signed out because Celerp is slow or restarting.

Only the API's own 401 on the session a browser holds ends a sign-in. An error answer,
a timeout or a refused connection leaves the cookies and the page where they were.
"""
from __future__ import annotations

import html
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
