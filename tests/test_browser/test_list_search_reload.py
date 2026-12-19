# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.browser


@pytest.mark.parametrize(("path", "key", "value"), [
    ("/manufacturing", "type", "invoice"),
    ("/manufacturing/production", "status", "completed"),
    ("/subscriptions", "status", "paused"),
])
def test_search_reloads_the_filtered_full_page(page, ui_server, path, key, value):
    page.goto(f"{path}?{key}={value}")
    field = page.locator("#search-input")
    field.fill("Sample")
    page.wait_for_url("**/*q=Sample*")
    url = urlsplit(page.url)
    assert url.path == path
    assert parse_qs(url.query)[key] == [value]
    page.reload()
    assert page.locator(".page-header").is_visible()
    assert field.input_value() == "Sample"
