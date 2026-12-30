# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The Finance menu's Chart of Accounts link is shown to exactly the readers its page lets in."""

from __future__ import annotations

import inspect

from ui.components.shell import module_nav
from ui.routes import settings_accounting


def test_chart_of_accounts_link_asks_the_permission_its_page_checks():
    [item] = [i for i in module_nav(None) if i.get("key") == "chart_of_accounts"]
    assert item["group"] == "Finance"
    assert item["href"] == "/settings/accounting?tab=chart"
    assert item["label_key"] == "settings_accounting.chart_of_accounts"
    page = inspect.getsource(settings_accounting)
    assert f'_check_permission(request, "{item["permission"]}")' in page
