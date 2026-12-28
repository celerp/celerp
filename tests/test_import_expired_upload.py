# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""An upload that is gone when Import or the error report is pressed says so and offers the upload form again:
it never reads as an import of nothing, and never goes back to the start without a word."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

import celerp.main
import ui.config
from ui import api_client as api
from ui.app import app as ui_app
from ui.i18n import t

_IMPORTS = ["/docs/import", "/lists/import", "/subscriptions/import", "/crm/import/contacts",
            "/accounting/import/chart", "/settings/import/locations", "/settings/import/taxes",
            "/settings/import/payment-terms", "/inventory/import"]


@pytest.fixture
async def pages(client, auth, monkeypatch, tmp_path):
    monkeypatch.setattr("celerp.config.settings.data_dir", tmp_path)
    monkeypatch.setattr(ui.config, "API_BASE", "http://api")
    for name in ("_get_bulk_transport", "_get_transport"):
        monkeypatch.setattr(api, name, lambda: ASGITransport(app=celerp.main.app))
    async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as c:
        c.cookies.update({"celerp_token": auth["headers"]["Authorization"].split()[1]})
        yield c


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["confirm", "errors"])
@pytest.mark.parametrize("base", _IMPORTS)
async def test_an_expired_upload_says_so_and_asks_for_the_file_again(pages, base, step):
    page = await pages.post(f"{base}/{step}", data={"csv_ref": "0" * 32})
    assert page.status_code == 200
    assert t("import.csv_expired") in page.text
    assert f'action="{base}/preview"' in page.text
    assert "import-result" not in page.text
