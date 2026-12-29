# Copyright (c) 2026 Noah Severs. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A sign-in the shared browser loses between two tests is one named error, never a run of
tests on the sign-in page and never repaired without a word. Each case drives the suite's own
keeper on a browser context of its own, so the shared one is left alone."""
from __future__ import annotations

import pytest

from .conftest import SharedSignIn, session_cookies, set_session_cookies

pytestmark = pytest.mark.browser


@pytest.fixture
def context(browser_context, ui_server, seeded_user):
    ctx = browser_context.browser.new_context(base_url=ui_server)
    ctx.add_cookies(session_cookies(seeded_user))
    yield ctx
    ctx.close()


@pytest.fixture
def sign_in(context, seeded_user):
    return SharedSignIn(context, session_cookies(seeded_user))


def _lands_on(context) -> str:
    page = context.new_page()
    page.goto("/settings", wait_until="domcontentloaded")
    url = page.url
    page.close()
    return url


def _run(sign_in, context, name: str) -> None:
    with sign_in.kept(name):
        assert "/login" not in _lands_on(context), name


def test_a_sign_in_lost_between_tests_is_one_error_naming_the_test_before(sign_in, context):
    _run(sign_in, context, "test_before")
    context.clear_cookies()

    with pytest.raises(pytest.fail.Exception) as reported:
        _run(sign_in, context, "test_after")
    assert "after test_before" in str(reported.value)
    assert "no sign-in cookie" in str(reported.value)

    _run(sign_in, context, "test_later")
    assert sign_in.loss() is None


def test_a_browser_left_signed_in_to_another_company_is_a_loss(sign_in, context, api):
    _run(sign_in, context, "test_before")
    other = api.post("/companies", json={"name": "Another company"}).json()
    set_session_cookies(context, other["access_token"], other["refresh_token"])

    with pytest.raises(pytest.fail.Exception, match="after test_before"):
        _run(sign_in, context, "test_after")
    _run(sign_in, context, "test_later")


@pytest.mark.parametrize("left", [[], [{"name": "celerp_token", "value": "ended", "domain": "127.0.0.1", "path": "/"}]],
                         ids=["no-cookies", "unreadable-token"])
def test_a_test_that_signs_out_on_purpose_is_not_a_loss(sign_in, context, left):
    with sign_in.kept("test_signs_out"):
        context.clear_cookies()
        context.add_cookies(left)
        assert "/login" in _lands_on(context)
    _run(sign_in, context, "test_later")


def test_a_lapsed_access_cookie_is_not_a_loss(context, seeded_user):
    access, refresh = session_cookies(seeded_user)
    lapsed = SharedSignIn(context, [{**access, "expires": 1.0}, refresh])
    lapsed.restore()
    assert [c["name"] for c in context.cookies()] == ["celerp_refresh"]
    _run(lapsed, context, "test_after_the_lapse")
