# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""SAL-012: a company whose business type is not a jewelry trade starts with Consignment Out and
Consignment In hidden from its side menu, through the company's menu choices (ENH-003). The owner
shows them again in Settings > Navigation; a company that has made its own menu choices keeps
exactly those. Nothing is stored for the default: it is derived from the business type."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from test_helpers import register_admin
import ui.app  # noqa: F401  (loads the modules, and with them the menu entries)
from ui.components.shell import visible_nav
from ui.nav_overrides import entry_id

KEY = "nav_overrides"
MEMO_ENTRIES = {"memos", "consignment-in"}


def _ids(settings: dict) -> set[str]:
    return {entry_id(i) for i in visible_nav(settings, "owner")}


@pytest.mark.parametrize("vertical", ["retail", "food_beverage", "saas", "blank"])
def test_a_non_jewelry_business_type_hides_memo_and_consignment(vertical):
    shown = _ids({"vertical": vertical})
    assert not shown & MEMO_ENTRIES
    # Only those two go: the same company with a choice of its own (a no-op order) shows the rest.
    assert shown == _ids({"vertical": vertical, KEY: {"entry_order": ["dashboard"]}}) - MEMO_ENTRIES


@pytest.mark.parametrize("vertical", ["gemstones", "watches", "coins_precious_metals"])
def test_a_jewelry_business_type_shows_memo_and_consignment(vertical):
    assert MEMO_ENTRIES <= _ids({"vertical": vertical})


def test_a_company_with_no_business_type_is_unchanged():
    assert MEMO_ENTRIES <= _ids({})
    assert _ids({}) == _ids(None)


def test_a_company_with_its_own_menu_choices_is_untouched():
    """Choices already saved are the company's menu: the business type default does not apply."""
    settings = {"vertical": "retail", KEY: {"hidden_groups": ["manufacturing"]}}
    assert MEMO_ENTRIES <= _ids(settings)


def test_the_default_never_shows_what_a_role_may_not_see():
    """The default only hides; a role without document access sees no memo entry either way."""
    from celerp.services.nav_overrides import business_type_default

    assert business_type_default({"vertical": "retail"}) == {"hidden_entries": sorted(MEMO_ENTRIES)}
    assert business_type_default({"vertical": "gemstones"}) == {}
    assert business_type_default({}) == {}


@pytest.mark.asyncio
async def test_the_owner_shows_them_again_in_settings_navigation(client, session):
    """Showing each hidden entry on the menu page keeps it shown, even once nothing else is hidden,
    and Reset goes back to the business type's default."""
    from celerp.main import app as api_app
    from celerp.models.company import Company
    from ui.app import app as ui_app

    tok = await register_admin(client)
    h = {"Authorization": f"Bearer {tok}"}
    assert (await client.post("/companies/me/business-type", json={"vertical": "retail"}, headers=h)).status_code == 200
    cid = (await client.get("/companies/me", headers=h)).json()["id"]

    def _bridged(t, timeout=10.0):
        return AsyncClient(transport=ASGITransport(app=api_app), base_url="http://test",
                           headers={"Authorization": f"Bearer {t}"}, follow_redirects=True)

    company = await session.get(Company, uuid.UUID(cid))
    with patch("ui.api_client._client", _bridged):
        async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                               follow_redirects=False, cookies={"celerp_token": tok}) as ui:
            page = (await ui.get("/settings/menu")).text
            assert 'data-entry="memos"' in page  # listed, so it can be shown again
            assert page.count("menu-editor__row--hidden") >= 2
            first = await ui.post("/settings/menu/hide", data={"kind": "entry", "id": "memos"})
            assert first.status_code == 200, first.text
            await session.refresh(company)
            assert _ids(company.settings) & MEMO_ENTRIES == {"memos"}
            second = await ui.post("/settings/menu/hide", data={"kind": "entry", "id": "consignment-in"})
            assert second.status_code == 200, second.text
            await session.refresh(company)
            assert MEMO_ENTRIES <= _ids(company.settings)
            assert KEY in company.settings  # the owner's choice is kept, not dropped as a reset

            reset = await ui.post("/settings/menu/reset")
            assert reset.status_code == 200, reset.text
    await session.refresh(company)
    assert KEY not in company.settings
    assert not _ids(company.settings) & MEMO_ENTRIES
