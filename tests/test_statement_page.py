# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The statement of account page under the reports."""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio


async def test_statement_page_shows_a_refusal_under_its_title(client, session):
    """A role the API refuses sees the statement page with the refusal, never a blank page."""
    from html import escape

    from celerp.services.permissions import missing_permission_text
    from test_helpers import perm_setup, ui_get
    from ui.i18n import t

    ctx = await perm_setup(client, session)
    page = await ui_get(ctx["operator_h"], "/reports/statement")
    assert page.status_code == 200
    assert escape(t("acct.soa_title")) in page.text
    assert escape(missing_permission_text("view_financial_reports"), quote=False) in page.text
