# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Settings navigation and forms with company reads supplied in memory."""

from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from fasthtml.common import Div, FastHTML, to_xml
from httpx import ASGITransport, AsyncClient

from ui import api_client as api
from ui.config import COOKIE_NAME
from ui.i18n import t
from ui.routes import (doctor, modules_page, settings, settings_accounting, settings_contacts, settings_general,
                       settings_inventory, settings_menu, settings_payments, settings_purchasing, settings_sales)


@pytest.fixture
async def client(monkeypatch):
    app = FastHTML()
    for routes in (settings, settings_general, settings_menu, doctor, modules_page,
                   settings_accounting, settings_contacts, settings_inventory, settings_purchasing, settings_sales):
        monkeypatch.setattr(routes, "base_shell", AsyncMock(side_effect=lambda *body, **kw: Div(*body)))
        if hasattr(routes, "_get_role"):
            monkeypatch.setattr(routes, "_get_role", lambda request: "owner")
        routes.setup_routes(app)
    monkeypatch.setattr(api, "get_company", AsyncMock(return_value={"settings": {}, "current_role": "owner", "timezone": "UTC"}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ui", follow_redirects=True,
                           cookies={COOKIE_NAME: "session"}) as ui:
        yield ui


async def test_side_menu_keeps_the_owner_tabs_and_global_config_title(client):
    general = BeautifulSoup((await client.get("/settings/general?tab=password")).text, "html.parser")
    menu = BeautifulSoup((await client.get("/settings/menu")).text, "html.parser")
    assert general.h1.text == menu.h1.text == t("nav.settings")
    assert menu.select_one(".tab--active")["href"] == "/settings/menu"
    assert [a["href"] for a in menu.select(".tab")] == [a["href"] for a in general.select(".tab")]
    assert not general.select_one(".breadcrumb-current")
    assert t("settings.tab_unavailable") not in general.text


async def test_unknown_tab_explains_fallback_and_does_not_echo_input(client, monkeypatch):
    monkeypatch.setattr(api, "get_users", AsyncMock(return_value={"items": []}))
    result = await client.get("/settings?tab=bogus%26tab%3Dusers")
    page = BeautifulSoup(result.text, "html.parser")
    assert page.select_one(".tab--active")["href"] == "/settings/general?tab=company"
    assert page.select_one(".flash--warning").text == t("settings.tab_unavailable")
    assert "bogus" not in page.text
    assert t("settings.tab_unavailable") not in (await client.get("/settings/general")).text


async def test_modules_health_and_payments_link_back_to_global_config(client, monkeypatch):
    monkeypatch.setattr(api, "get_start_report", AsyncMock(return_value={"held_back": None}))
    monkeypatch.setattr(api, "doctor_report", AsyncMock(return_value={"results": []}))
    payments = settings_payments._page(False, False, {}, [], False, False)
    for html in ((await client.get("/modules?tab=marketplace")).text, (await client.get("/doctor")).text, to_xml(payments)):
        page = BeautifulSoup(html, "html.parser")
        assert page.select_one('.settings-breadcrumb a[href="/settings/general"]').text == t("nav.settings")
    panel = modules_page._local_panel([], owner=True, catalog_view=modules_page._CatalogView([]))
    form = BeautifulSoup(to_xml(panel), "html.parser").select_one('form[hx-post="/modules/import"]')
    assert form["hx-trigger"] == "change"
    assert form.select_one('input.form-input[type=file][accept=".zip"][required]')


async def test_finance_rules_use_the_chart_and_only_replace_the_list(client, monkeypatch):
    chart = [{"code": "5", "name": "Costs", "is_active": True},
             {"code": "51", "name": "Fees", "parent_code": "5", "is_active": True},
             {"code": "52", "name": "Closed", "is_active": False}]
    monkeypatch.setattr(api, "get_chart", AsyncMock(return_value={"items": chart}))
    monkeypatch.setattr(api, "get_bank_accounts", AsyncMock(return_value={"items": []}))
    monkeypatch.setattr(api, "get_recon_rules", AsyncMock(return_value={"items": [{"id": "a"}]}))
    path = "/settings/accounting?tab=rules"
    page = BeautifulSoup((await client.get(path)).text, "html.parser")
    assert page.select_one(".breadcrumb-current").text == t("nav.group.finance")
    assert [o.text for o in page.select('[role="option"]')] == ["51 Fees"]
    assert page.select_one('input[type=hidden][name=target_account_code]')
    assert page.select_one('form[hx-select="#rules-list"]')
    assert page.select_one('button[hx-delete][hx-select="#rules-list"]')
    monkeypatch.setattr(api, "get_chart", AsyncMock(side_effect=api.APIError(403, "Unavailable")))
    fallback = BeautifulSoup((await client.get(path)).text, "html.parser")
    assert fallback.select_one("input[type=text][name=target_account_code]")


async def test_numbering_lists_stock_counters_only_in_inventory(client, monkeypatch):
    monkeypatch.setattr(api, "get_taxes", AsyncMock(return_value=[]))
    for read in ("get_locations", "list_import_batches", "get_all_category_schemas"):
        monkeypatch.setattr(api, read, AsyncMock(return_value={}))
    types = ["audit", "transfer", "writeoff", "quotation"]
    monkeypatch.setattr(api, "get_doc_sequences", AsyncMock(return_value=[{"doc_type": d} for d in types]))
    for section, expected in (("inventory", types[:3]), ("sales", types[3:])):
        path = f"/settings/{section}?tab=numbering"
        page = BeautifulSoup((await client.get(path)).text, "html.parser")
        assert page.select_one(".tab--active")["href"] == path
        assert [r["data-numbering-type"] for r in page.select(".settings-card [data-numbering-type]")] == expected


async def test_refused_category_deletion_keeps_the_row(client, monkeypatch):
    monkeypatch.setattr(api, "delete_category", AsyncMock(side_effect=api.APIError(409, "In use")))
    response = await client.delete("/settings/categories/Coffee")
    assert response.headers["HX-Reswap"] == "none"
    assert "In use" in response.headers["HX-Trigger"]


@pytest.mark.parametrize("section, default", [
    ("sales", "taxes"), ("purchasing", "taxes"), ("contacts", "payment-terms"),
    ("inventory", "locations"), ("accounting", "bank-accounts"),
])
async def test_unknown_module_tab_marks_the_visible_default(client, monkeypatch, section, default):
    for read in ("get_taxes", "get_purchasing_taxes", "get_payment_terms"):
        monkeypatch.setattr(api, read, AsyncMock(return_value=[]))
    for read in ("get_locations", "list_import_batches", "get_all_category_schemas", "get_bank_accounts"):
        monkeypatch.setattr(api, read, AsyncMock(return_value={}))
    path = f"/settings/{section}?tab="
    page = BeautifulSoup((await client.get(path + "missing")).text, "html.parser")
    assert page.select_one(".tab--active")["href"] == path + default
    assert page.select_one(".flash--warning").text == t("settings.tab_unavailable")
    assert t("settings.tab_unavailable") not in (await client.get(path + default)).text
