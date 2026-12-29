# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A page shows one breadcrumb trail. A page that names its own trail (Settings > Tax compliance >
Credentials) does not also get the list header's Dashboard > page trail (GEN-093)."""
from __future__ import annotations

import pytest

from ui.routes import tax_compliance, tax_returns

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("path", [tax_compliance.SETTINGS_PATH, tax_compliance.CREDENTIALS_PATH,
                                  tax_compliance.APPROVAL_PATH, tax_compliance.OPERATIONS_PATH, tax_returns.LIST])
async def test_a_page_with_its_own_trail_shows_one_breadcrumb_trail(owner_ui, path):
    r = await owner_ui.get(path)
    assert r.status_code == 200, (path, r.status_code)
    assert r.text.count('class="breadcrumbs"') == 1, path
