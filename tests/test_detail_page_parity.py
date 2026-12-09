# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-026 on the contact page: its cards read in one column within the detail width that
documents and items keep to (1040px), and the header holds its action (Delete) beside the
title, where every record page has it, instead of a bar of its own."""
from __future__ import annotations

import httpx
import pytest
from bs4 import BeautifulSoup

from test_helpers import register_admin
from ui.i18n import t


@pytest.fixture
def ui(monkeypatch):
    import celerp.main
    import ui.api_client as api
    from ui.app import app as ui_app

    def make(token=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
        merged = {**(headers or {}), **({"Authorization": f"Bearer {token}"} if token else {})}
        return httpx.AsyncClient(base_url="http://api", headers=merged, timeout=timeout,
                                 transport=httpx.ASGITransport(app=celerp.main.app), follow_redirects=follow_redirects)

    monkeypatch.setattr(api, "_local_client", make)
    return lambda tok: httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_app), base_url="http://ui",
                                         cookies={"celerp_token": tok})


@pytest.mark.asyncio
async def test_contact_page_is_one_capped_column_with_delete_in_its_header(client, ui):
    tok = await register_admin(client)
    r = await client.post("/crm/contacts", json={"name": "Parity Co", "contact_type": "customer"},
                          headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code in (200, 201), r.text
    async with ui(tok) as c:
        page = await c.get(f"/contacts/{r.json()['id']}")
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    layout = soup.select_one(".detail-layout")
    assert {"detail-layout--single", "detail-page"} <= set(layout.get("class", []))
    delete = soup.select_one("#contact-delete-btn")
    assert delete is not None and delete.find_parent(class_="page-header") is not None
    assert delete.get_text(strip=True) == t("btn.delete_contact")
    assert soup.select_one(".action-bar") is None
