# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""GEN-048: the Customers and Vendors lists sit on the shared list kit: list_page_header with the
page's actions, then one filters panel whose Search is the same live search as before (q, the
same htmx target and URL), and the column manager, bulk toolbar and table below it."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import pytest
from httpx import ASGITransport, AsyncClient

from list_kit_support import list_kit, search_field
from test_helpers import make_test_token

_COMPANY = {"id": "c1", "name": "Co", "settings": {}, "current_role": "owner"}
_ACME = {"id": "contact:acme", "entity_id": "contact:acme", "name": "Acme Corp", "contact_type": "customer"}
_BETA = {"id": "contact:beta", "entity_id": "contact:beta", "name": "Beta Ltd", "contact_type": "customer"}


def _list_contacts():
    async def _fake(token, params):
        q = (params.get("q") or "").lower()
        rows = [c for c in (_ACME, _BETA) if q in c["name"].lower()]
        return {"items": rows, "total": len(rows)}
    return AsyncMock(side_effect=_fake)


async def _get(path: str, params: dict | None = None):
    from ui.app import app as ui_app
    fake = _list_contacts()
    with patch("ui.api_client.list_contacts", new=fake), \
         patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui") as client:
            client.cookies.update({"celerp_token": make_test_token(role="owner")})
            r = await client.get(path, params=params or {})
    assert r.status_code == 200, r.text[:300]
    return r, fake


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["customer", "vendor"])
async def test_contact_list_is_on_the_list_kit(kind):
    r, _ = await _get(f"/contacts/{kind}s", {"q": "acme"})
    soup, page, panel = list_kit(r.text)
    assert panel["action"] == f"/contacts/{kind}s"
    search = search_field(panel)
    assert search["value"] == "acme"
    assert search["hx-get"] == f"/contacts/content?type={kind}"
    assert search["hx-target"] == "#contacts-content"
    assert panel.select_one("a.filter-reset")["href"] == f"/contacts/{kind}s"
    # The header keeps every action; the old in-header search is gone.
    header = page.select_one(".page-header")
    assert header.select_one("button[hx-post^='/contacts/create']") is not None
    assert header.select_one(f"a[href='/contacts/{kind}s/export/csv']") is not None
    assert header.select_one("a[href='/crm/import/contacts']") is not None
    assert header.select_one("input[name=q]") is None and header.select_one(".search-scope") is None
    # Column manager, bulk toolbar and the table stay on the page, inside the kit wrapper.
    for selector in (".column-manager-row", "#contact-bulk-toolbar", "#contacts-content"):
        assert page.select_one(selector) is not None, selector


@pytest.mark.asyncio
async def test_contact_search_still_returns_the_same_contacts():
    r, fake = await _get("/contacts/content", {"type": "customer", "q": "beta"})
    assert fake.await_args.args[1]["q"] == "beta"
    assert "Beta Ltd" in r.text and "Acme Corp" not in r.text
    r, fake = await _get("/contacts/customers", {"q": "beta"})
    # One read for the rows, and one without the search for the card that counts every customer.
    assert [call.args[1].get("q") for call in fake.await_args_list] == ["beta", None]
    assert "Beta Ltd" in r.text and "Acme Corp" not in r.text
