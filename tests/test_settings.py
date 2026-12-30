# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Tests for Phase 6 settings restructure.

Covers:
  - /settings redirect (to /settings/general)
  - /settings/general renders (company tab)
  - /settings/sales renders (taxes tab)
  - /settings/inventory renders (locations tab)
  - Default "Head Office" location seeded on registration
"""

from __future__ import annotations

import base64
import json
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from unittest.mock import AsyncMock, patch, MagicMock

from test_helpers import make_test_token, authed_cookies, with_versions
from ui.api_client import APIError


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def ui_client():
    from ui.app import app as ui_app
    async with AsyncClient(
        transport=ASGITransport(app=ui_app),
        base_url="http://ui",
        follow_redirects=False,
    ) as c:
        yield c


def _authed(token: str | None = None, role: str = "owner") -> dict:
    return {"celerp_token": token or make_test_token(role=role)}


def _role_from_token(token: str | None) -> str:
    if not token:
        return "owner"
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims.get("role") or "owner"
    except Exception:
        return "owner"


_COMPANY = {
    "name": "Test Corp",
    "currency": "USD",
    "timezone": "UTC",
    "fiscal_year_start": "01-01",
    "settings": {},
    "current_role": "owner",
}
_TAXES = with_versions([{"name": "VAT", "rate": 7.0, "tax_type": "sales", "is_default": True, "description": ""}])
_TERMS = [{"name": "Net 30", "days": 30, "description": ""}]
_USERS = [{"id": "u1", "name": "Alice", "email": "alice@example.com", "role": "admin", "is_active": True}]
_MODULES = []


@pytest.fixture(autouse=True)
def _auth_company():
    """The rewritten permission gates read the caller's role from the API's
    get_company response. Default every settings test to a company whose role
    matches its own token so authenticated pages render."""
    async def _get_company(token=None):
        return {**_COMPANY, "current_role": _role_from_token(token)}
    with patch("ui.api_client.get_company", new=AsyncMock(side_effect=_get_company)):
        yield


def _common_mocks():
    return (
        patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
        patch("ui.api_client.get_taxes", new=AsyncMock(return_value=_TAXES)),
        patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=_TERMS)),
        patch("ui.api_client.get_users", new=AsyncMock(return_value={"items": _USERS, "total": 1})),
        patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
        patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
        patch("ui.api_client.list_import_batches", new=AsyncMock(return_value={"batches": []})),
        patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={})),
        patch("ui.api_client.get_item_schema", new=AsyncMock(return_value=[])),
    )


# ── Redirect test ─────────────────────────────────────────────────────────────

class TestSettingsRedirect:

    @pytest.mark.asyncio
    async def test_settings_redirect(self, ui_client):
        """GET /settings returns 302 to /settings/general."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings")
        assert r.status_code == 302
        assert "/settings/general" in r.headers.get("location", "")

    @pytest.mark.asyncio
    async def test_settings_redirect_tab_taxes(self, ui_client):
        """GET /settings?tab=taxes redirects to /settings/sales?tab=taxes."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings?tab=taxes")
        assert r.status_code == 302
        assert "/settings/sales?tab=taxes" in r.headers.get("location", "")

    @pytest.mark.asyncio
    async def test_settings_redirect_tab_locations(self, ui_client):
        """GET /settings?tab=locations redirects to /settings/inventory?tab=locations."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings?tab=locations")
        assert r.status_code == 302
        assert "/settings/inventory?tab=locations" in r.headers.get("location", "")

    @pytest.mark.asyncio
    async def test_settings_redirect_tab_schema(self, ui_client):
        """GET /settings?tab=schema redirects to /settings/inventory?tab=category-library."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings?tab=schema")
        assert r.status_code == 302
        assert "/settings/inventory?tab=category-library" in r.headers.get("location", "")

    @pytest.mark.asyncio
    async def test_settings_redirect_tab_users(self, ui_client):
        """GET /settings?tab=users redirects to /settings/general?tab=users."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings?tab=users")
        assert r.status_code == 302
        assert "/settings/general?tab=users" in r.headers.get("location", "")

    @pytest.mark.asyncio
    async def test_settings_redirect_tab_connectors_falls_to_general(self, ui_client):
        """GET /settings?tab=connectors falls back to /settings/general: the sales
        connectors stub is gone, so the legacy tab key is no longer a known target."""
        ui_client.cookies.update(_authed())
        r = await ui_client.get("/settings?tab=connectors")
        assert r.status_code == 302
        assert "/settings/general" in r.headers.get("location", "")


# ── General settings page ─────────────────────────────────────────────────────

class TestSettingsGeneral:

    @pytest.mark.asyncio
    async def test_settings_general_renders(self, ui_client):
        """GET /settings/general?tab=company returns 200."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
            patch("ui.api_client.get_users", new=AsyncMock(return_value={"items": _USERS, "total": 1})),
            patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
        ):
            r = await ui_client.get("/settings/general?tab=company")
        assert r.status_code == 200
        assert b"Settings" in r.content

    @pytest.mark.asyncio
    async def test_settings_general_users_tab(self, ui_client):
        """GET /settings/general?tab=users returns 200 with user data."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
            patch("ui.api_client.get_users", new=AsyncMock(return_value={"items": _USERS, "total": 1})),
            patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
        ):
            r = await ui_client.get("/settings/general?tab=users")
        assert r.status_code == 200
        assert b"Alice" in r.content

    @pytest.mark.asyncio
    async def test_settings_general_has_no_modules_tab(self, ui_client):
        """Modules moved to its own /modules page; the settings tab is gone."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
            patch("ui.api_client.get_users", new=AsyncMock(return_value={"items": [], "total": 0})),
        ):
            r = await ui_client.get("/settings/general")
        assert r.status_code == 200
        assert b"?tab=modules" not in r.content

    @pytest.mark.asyncio
    async def test_settings_general_unauthenticated(self, ui_client):
        """GET /settings/general without auth cookie → 302 to /login."""
        r = await ui_client.get("/settings/general")
        assert r.status_code == 302
        assert "/login" in r.headers.get("location", "")


# ── Sales settings page ───────────────────────────────────────────────────────

class TestSettingsSales:

    @pytest.mark.asyncio
    async def test_settings_sales_renders(self, ui_client):
        """GET /settings/sales?tab=taxes returns 200."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_taxes", new=AsyncMock(return_value=_TAXES)),
            patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=_TERMS)),
            patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
        ):
            r = await ui_client.get("/settings/sales?tab=taxes")
        assert r.status_code == 200
        assert b"VAT" in r.content

    @pytest.mark.asyncio
    async def test_settings_sales_terms_conditions_tab(self, ui_client):
        """GET /settings/sales?tab=terms-conditions returns 200."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_taxes", new=AsyncMock(return_value=_TAXES)),
            patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
            patch("ui.api_client.get_terms_conditions", new=AsyncMock(return_value=[
                {"name": "Standard Sales Terms", "text": "Goods remain property...", "doc_types": ["invoice"], "is_default": True},
            ])),
        ):
            r = await ui_client.get("/settings/sales?tab=terms-conditions")
        assert r.status_code == 200
        assert b"Standard Sales Terms" in r.content

    @pytest.mark.asyncio
    async def test_settings_sales_unauthenticated(self, ui_client):
        """GET /settings/sales without auth cookie → 302 to /login."""
        r = await ui_client.get("/settings/sales")
        assert r.status_code == 302
        assert "/login" in r.headers.get("location", "")


# ── Inventory settings page ───────────────────────────────────────────────────

class TestSettingsInventory:

    @pytest.mark.asyncio
    async def test_settings_inventory_renders(self, ui_client):
        """GET /settings/inventory?tab=locations returns 200."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
            patch("ui.api_client.list_import_batches", new=AsyncMock(return_value={"batches": []})),
            patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={})),
        ):
            r = await ui_client.get("/settings/inventory?tab=locations")
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_settings_inventory_category_library_tab(self, ui_client):
        """GET /settings/inventory?tab=categories returns 200 with Browse Library section."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
            patch("ui.api_client.list_import_batches", new=AsyncMock(return_value={"batches": []})),
            patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_category_display_names", new=AsyncMock(return_value={})),
            patch("ui.api_client.list_verticals_categories", new=AsyncMock(return_value=[])),
            patch("ui.api_client.list_verticals_presets", new=AsyncMock(return_value=[])),
        ):
            r = await ui_client.get("/settings/inventory?tab=categories")
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_settings_inventory_unauthenticated(self, ui_client):
        """GET /settings/inventory without auth cookie → 302 to /login."""
        r = await ui_client.get("/settings/inventory")
        assert r.status_code == 302
        assert "/login" in r.headers.get("location", "")


# ── Default location seeding ──────────────────────────────────────────────────

class TestDefaultLocationSeeded:

    @pytest.mark.asyncio
    async def test_default_location_seeded_on_registration(self, client, session):
        """Registration creates a 'Head Office' location as the default."""
        from sqlalchemy import select
        from celerp.models.company import Location, Company

        payload = {
            "company_name": "LocSeedCo",
            "email": f"loctest_{uuid.uuid4().hex[:8]}@example.com",
            "name": "Loc Tester",
            "password": "testpass123",
        }
        r = await client.post("/auth/register", json=payload)
        assert r.status_code == 200, r.text

        # Use the test session (same DB the test client uses)
        company = await session.scalar(
            select(Company).where(Company.name == "LocSeedCo")
        )
        assert company is not None
        loc = await session.scalar(
            select(Location).where(
                Location.company_id == company.id,
                Location.name == "Head Office",
            )
        )
        assert loc is not None, "Head Office location should be seeded on registration"
        assert loc.is_default is True
        assert loc.type == "office"


# ── Company Addresses section tests ──────────────────────────────────────────

class TestCompanyAddressesUI:

    @pytest.mark.asyncio
    async def test_demo_data_section_removed(self, ui_client):
        """Company tab HTML must NOT contain 'Demo Data' or 'Reload Demo Items'."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=_COMPANY)),
            patch("ui.api_client.get_users", new=AsyncMock(return_value={"items": _USERS, "total": 1})),
            patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
            patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
        ):
            r = await ui_client.get("/settings/general?tab=company")
        assert r.status_code == 200
        assert b"Demo Data" not in r.content
        assert b"Reload Demo Items" not in r.content


class TestCategoriesCRUDUI:

    @pytest.mark.asyncio
    async def test_categories_tab_has_add_form(self, ui_client):
        """Tab=categories must render an Add Category form with new_category_name input."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
            patch("ui.api_client.list_import_batches", new=AsyncMock(return_value={"batches": []})),
            patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={})),
            patch("ui.api_client.get_category_display_names", new=AsyncMock(return_value={})),
            patch("ui.api_client.list_verticals_categories", new=AsyncMock(return_value=[])),
            patch("ui.api_client.list_verticals_presets", new=AsyncMock(return_value=[])),
        ):
            r = await ui_client.get("/settings/inventory?tab=categories")
        assert r.status_code == 200
        assert "new_category_name" in r.text

    @pytest.mark.asyncio
    async def test_categories_tab_rows_have_delete_button(self, ui_client):
        """Applied categories table rows must have a delete affordance."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_locations", new=AsyncMock(return_value={"items": [], "total": 0})),
            patch("ui.api_client.list_import_batches", new=AsyncMock(return_value={"batches": []})),
            patch("ui.api_client.get_all_category_schemas", new=AsyncMock(return_value={"gems": []})),
            patch("ui.api_client.get_company_category_schemas", new=AsyncMock(return_value={"gems": []})),
            patch("ui.api_client.get_category_display_names", new=AsyncMock(return_value={})),
            patch("ui.api_client.list_verticals_categories", new=AsyncMock(return_value=[])),
            patch("ui.api_client.list_verticals_presets", new=AsyncMock(return_value=[])),
        ):
            r = await ui_client.get("/settings/inventory?tab=categories")
        assert r.status_code == 200
        # Delete affordance: either hx-delete or a delete button targeting /settings/categories/gems
        assert "/settings/categories/gems" in r.text


class TestLocaleKeys:
    def test_new_category_name_in_all_locales(self):
        """settings.new_category_name must exist in all 11 locale files."""
        import json
        import os
        locales_dir = os.path.join(os.path.dirname(__file__), "..", "ui", "locales")
        langs = ["en", "ar", "de", "es", "fr", "id", "it", "ja", "pt", "th", "vi"]
        for lang in langs:
            path = os.path.join(locales_dir, f"{lang}.json")
            with open(path) as f:
                data = json.load(f)
            assert "settings.new_category_name" in data, f"Missing settings.new_category_name in {lang}.json"


# ── Issue 2: protected price list deletion ────────────────────────────────────

class TestProtectedPriceListDeletion:
    @pytest.mark.asyncio
    async def test_cannot_delete_retail(self, ui_client):
        """DELETE /settings/price-lists/<idx> for Retail must return error fragment."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[
                {"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail"},
            ])),
            patch("ui.api_client.get_default_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.patch_price_lists", new=AsyncMock(return_value=None)),
        ):
            resp = await ui_client.delete("/settings/price-lists/2")
        assert resp.status_code == 200
        assert "celerpToast" in resp.headers.get("HX-Trigger", "")

    @pytest.mark.asyncio
    async def test_cannot_delete_cost(self, ui_client):
        """DELETE /settings/price-lists/<idx> for Cost must return error fragment."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[
                {"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail"},
            ])),
            patch("ui.api_client.get_default_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.patch_price_lists", new=AsyncMock(return_value=None)),
        ):
            resp = await ui_client.delete("/settings/price-lists/0")
        assert resp.status_code == 200
        assert "celerpToast" in resp.headers.get("HX-Trigger", "")

    @pytest.mark.asyncio
    async def test_cannot_delete_wholesale(self, ui_client):
        """DELETE /settings/price-lists/<idx> for Wholesale must return error fragment."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[
                {"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail"},
            ])),
            patch("ui.api_client.get_default_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.patch_price_lists", new=AsyncMock(return_value=None)),
        ):
            resp = await ui_client.delete("/settings/price-lists/1")
        assert resp.status_code == 200
        assert "celerpToast" in resp.headers.get("HX-Trigger", "")

    @pytest.mark.asyncio
    async def test_can_delete_custom_price_list(self, ui_client):
        """DELETE /settings/price-lists/<idx> for a user-added list must succeed."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[
                {"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail"}, {"name": "VIP"},
            ])),
            patch("ui.api_client.get_default_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.get_base_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.patch_price_lists", new=AsyncMock(return_value=None)),
        ):
            resp = await ui_client.delete("/settings/price-lists/3")
        # Should redirect (204) or succeed without an error fragment
        assert resp.status_code in (200, 204)
        if resp.status_code == 200:
            assert "flash--error" not in resp.text

    @pytest.mark.asyncio
    async def test_cannot_delete_base_price_list(self, ui_client):
        """DELETE /settings/price-lists/<idx> for the base price list must return error fragment."""
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(return_value=[
                {"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail"}, {"name": "VIP"},
            ])),
            patch("ui.api_client.get_default_price_list", new=AsyncMock(return_value="Retail")),
            patch("ui.api_client.get_base_price_list", new=AsyncMock(return_value="VIP")),
            patch("ui.api_client.patch_price_lists", new=AsyncMock(return_value=None)),
        ):
            resp = await ui_client.delete("/settings/price-lists/3")
        assert resp.status_code == 200
        assert "celerpToast" in resp.headers.get("HX-Trigger", "")
        assert "base price list" in resp.headers.get("HX-Trigger", "")


class TestPriceListIncludesTax:
    @pytest.mark.asyncio
    async def test_column_shows_the_flag_and_a_pick_saves_a_boolean(self, ui_client):
        """The price lists table shows each list's Prices include tax as Yes or No; picking
        one saves it as true or false, and the cell redraws from what the server holds."""
        from fasthtml.common import to_xml
        from ui.routes.settings import _price_lists_tab
        lists = [{"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail", "prices_include_tax": True}]
        page = to_xml(_price_lists_tab(lists, "Retail", "Retail"))
        assert "Prices include tax" in page
        assert "/settings/price-lists/2/prices_include_tax/edit" in page

        ui_client.cookies.update(_authed())
        saved = AsyncMock(return_value=None)
        with (
            patch("ui.api_client.get_price_lists", new=AsyncMock(side_effect=[
                [dict(pl) for pl in lists], [dict(pl) for pl in lists],
                [{"name": "Cost"}, {"name": "Wholesale"}, {"name": "Retail", "prices_include_tax": False}],
            ])),
            patch("ui.api_client.patch_price_lists", new=saved),
        ):
            edit = await ui_client.get("/settings/price-lists/2/prices_include_tax/edit")
            resp = await ui_client.patch("/settings/price-lists/2/prices_include_tax", data={"value": "false"})
        assert 'value="true" selected' in edit.text
        assert saved.await_args.args[1][2]["prices_include_tax"] is False
        assert resp.status_code == 200
        assert ">No<" in resp.text

# ── Restore journey: post-restart notice ──────────────────────────────────────

class TestRestoreJourneyNotice:
    @pytest.mark.asyncio
    async def test_login_says_the_backup_was_restored_and_keeps_the_details(self, ui_client, monkeypatch, tmp_path):
        """The sign-in page, which anyone can open, says the backup was restored and how
        to sign in. The warnings and the safety copy's path (a server path naming the
        account's profile) wait for the installation owner's first signed-in page."""
        import json as _json
        from celerp.config import settings
        from celerp.services.backup_import import RESTORE_NOTICE_FILE

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        (tmp_path / RESTORE_NOTICE_FILE).write_text(_json.dumps({
            "warnings": ["celerp-fictional"],
            "safety_archive": "/data/recovery-safety/pre-recovery.celerp-backup",
            "restart_scheduled": True,
        }))
        with patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)):
            for _ in range(2):
                r = await ui_client.get("/login")
                assert r.status_code == 200
                assert "Backup restored. Sign in with the credentials from the backup." in r.text
                assert "celerp-fictional" not in r.text
                assert "/data/recovery-safety/pre-recovery.celerp-backup" not in r.text
            assert (tmp_path / RESTORE_NOTICE_FILE).exists()

    @pytest.mark.asyncio
    async def test_restore_notice_wins_over_the_eviction_redirect(self, ui_client, monkeypatch, tmp_path):
        """A recovery ends every session, so the open page's event stream sends the
        browser to /login?reason=evicted. The recovery is the true reason: the user
        sees that the backup was restored, never "a new session was started"."""
        import json as _json
        from celerp.config import settings
        from celerp.services.backup_import import RESTORE_NOTICE_FILE

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        (tmp_path / RESTORE_NOTICE_FILE).write_text(_json.dumps({
            "warnings": [], "safety_archive": "/data/recovery-safety/pre-recovery.celerp-backup",
            "restart_scheduled": False,
        }))
        with patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)):
            r = await ui_client.get("/login?reason=evicted&next=%2Fsettings%2Fsystem-recovery")
            assert r.status_code == 200
            assert "Backup restored. Sign in with the credentials from the backup." in r.text
            assert "a new session was started" not in r.text

            (tmp_path / RESTORE_NOTICE_FILE).unlink()
            r2 = await ui_client.get("/login?reason=evicted")
            assert "a new session was started" in r2.text  # an ordinary eviction is unchanged
            assert '<a href="https://celerp.com/pricing" target="_blank" rel="noopener noreferrer">relay service</a>' in r2.text

    @pytest.mark.asyncio
    async def test_failed_recovery_is_the_reason_given_at_sign_in(self, ui_client, monkeypatch, tmp_path):
        """A failed recovery also ends every session. The sign-in page says the recovery
        did not complete, never "a new session was started"; its details (server paths)
        stay for the owner's first signed-in page, so the record is not consumed here."""
        import json as _json
        from celerp.config import settings
        from celerp.services.backup_import import RECOVERY_FAILURE_FILE

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        (tmp_path / RECOVERY_FAILURE_FILE).write_text(_json.dumps({
            "message": "System Recovery did not complete: Access is denied: /data/staging",
            "detail": "Access is denied: /data/staging",
        }))
        with patch("ui.routes.auth.bootstrap_status", new=AsyncMock(return_value=True)):
            r = await ui_client.get("/login?reason=evicted&next=%2Fsettings%2Fsystem-recovery")
            assert r.status_code == 200
            assert "System Recovery did not complete. The installation was put back as it was before." in r.text
            assert "a new session was started" not in r.text
            assert "/data/staging" not in r.text
            assert (tmp_path / RECOVERY_FAILURE_FILE).exists()


@pytest.mark.asyncio
async def test_sales_tab_connectors_falls_back_to_taxes(ui_client):
    """GET /settings/sales?tab=connectors renders the taxes tab: the coming-soon
    connectors stub is deleted, so the unknown tab key falls back to the default."""
    ui_client.cookies.update(_authed())
    with (
        patch("ui.api_client.get_taxes", new=AsyncMock(return_value=_TAXES)),
        patch("ui.api_client.get_payment_terms", new=AsyncMock(return_value=_TERMS)),
        patch("ui.api_client.get_modules", new=AsyncMock(return_value=_MODULES)),
    ):
        r = await ui_client.get("/settings/sales?tab=connectors")
    assert r.status_code == 200
    assert b"VAT" in r.content
    assert b"Coming soon" not in r.content


@pytest.mark.asyncio
async def test_settings_inline_save_persists_auto_complete(ui_client):
    """Option A: POST /settings/manufacturing saves inline - a 200 whose corner-toast
    trigger confirms the save, not a 303 reload - and passes auto_complete_work_orders
    through to the client."""
    saved = AsyncMock(return_value={})
    ui_client.cookies.update(_authed())
    with patch("ui.api_client.update_mfg_settings", new=saved):
        r = await ui_client.post(
            "/settings/manufacturing",
            data={"auto_complete_work_orders": "1", "auto_create_work_orders": "1"},
        )
    assert r.status_code == 200
    assert "Settings saved." in r.headers.get("HX-Trigger", "")
    saved.assert_awaited_once()
    payload = saved.await_args.args[1]
    assert payload["auto_complete_work_orders"] is True


# ── Reorder digest upsell nudge ───────────────────────────────────────────────

class TestReorderDigestUpsell:
    """POST /settings/inventory/reorder: a non-paid user who flips the low-stock
    digest off->on saves the setting and is nudged toward Connect delivery; a
    paid user, a re-check (already on), or a relay-status failure gets no nudge."""

    _URL = "/settings/inventory/reorder"

    def _post_data(self) -> dict:
        return {
            "reorder_alert_email": "1",
            "reorder_alerts_enabled": "1",
            "inventory_method": "fifo",
        }

    @pytest.mark.asyncio
    async def test_reorder_digest_paid_no_upsell(self, ui_client):
        """A paid user's save consults relay status and redirects saved=1 with no upsell=1."""
        prior = {**_COMPANY, "reorder_alert_email": False}
        relay = AsyncMock(return_value={"connected": True, "tier": "cloud"})
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=prior)),
            patch("ui.api_client.patch_company", new=AsyncMock()) as patch_co,
            patch("ui.api_client.get_relay_status", new=relay),
        ):
            r = await ui_client.post(self._URL, data=self._post_data())
        assert r.status_code == 303
        loc = r.headers.get("location", "")
        assert "tab=reorder" in loc and "saved=1" in loc
        assert "upsell=1" not in loc
        relay.assert_awaited()  # paid branch requires the relay status to be consulted
        assert patch_co.await_args.args[1]["reorder_alert_email"] is True

    @pytest.mark.asyncio
    async def test_reorder_digest_recheck_no_modal(self, ui_client):
        """A non-paid save that leaves the digest already-on emits no upsell=1 (transition-only)."""
        prior = {**_COMPANY, "reorder_alert_email": True}
        relay = AsyncMock(return_value={"connected": False, "tier": None})
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=prior)),
            patch("ui.api_client.patch_company", new=AsyncMock()),
            patch("ui.api_client.get_relay_status", new=relay),
        ):
            r = await ui_client.post(self._URL, data=self._post_data())
        assert r.status_code == 303
        loc = r.headers.get("location", "")
        assert "saved=1" in loc
        assert "upsell=1" not in loc
        relay.assert_awaited()  # status is still consulted, but no off->on flip means no nudge

    @pytest.mark.asyncio
    async def test_reorder_digest_relay_error_skips_modal(self, ui_client):
        """When relay status errors on the off->on save, the setting still saves and no upsell=1."""
        prior = {**_COMPANY, "reorder_alert_email": False}
        relay = AsyncMock(side_effect=APIError(503, "relay down"))
        ui_client.cookies.update(_authed())
        with (
            patch("ui.api_client.get_company", new=AsyncMock(return_value=prior)),
            patch("ui.api_client.patch_company", new=AsyncMock()) as patch_co,
            patch("ui.api_client.get_relay_status", new=relay),
        ):
            r = await ui_client.post(self._URL, data=self._post_data())
        assert r.status_code == 303
        loc = r.headers.get("location", "")
        assert "saved=1" in loc
        assert "upsell=1" not in loc
        relay.assert_awaited()  # the read was attempted, then swallowed
        assert patch_co.await_args.args[1]["reorder_alert_email"] is True  # saved as submitted


class TestSettingsListDelete:
    """DELETE /settings/<list>/<idx> on a list kept as one array (taxes, payment terms)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("prefix", "get_fn", "patch_fn", "redirect"), [
        ("taxes", "get_taxes", "patch_taxes", "/settings/sales?tab=taxes"),
        ("purchasing-terms", "get_purchasing_payment_terms", "patch_purchasing_payment_terms",
         "/settings/purchasing?tab=terms"),
    ])
    async def test_deleting_a_row_saves_the_rest_and_returns_to_the_list(self, ui_client, prefix, get_fn, patch_fn, redirect):
        ui_client.cookies.update(_authed())
        save = AsyncMock(return_value=None)
        with patch(f"ui.api_client.{get_fn}", new=AsyncMock(return_value=[{"name": "A"}, {"name": "B"}, {"name": "C"}])), \
                patch(f"ui.api_client.{patch_fn}", new=save):
            resp = await ui_client.delete(f"/settings/{prefix}/1")
        assert resp.status_code == 204
        assert resp.headers["HX-Redirect"] == redirect
        assert save.await_args.args[1] == [{"name": "A"}, {"name": "C"}]

    @pytest.mark.asyncio
    async def test_a_row_that_is_not_there_saves_nothing(self, ui_client):
        ui_client.cookies.update(_authed())
        save = AsyncMock(return_value=None)
        with patch("ui.api_client.get_taxes", new=AsyncMock(return_value=[{"name": "A"}])), \
                patch("ui.api_client.patch_taxes", new=save):
            resp = await ui_client.delete("/settings/taxes/5")
        assert resp.status_code == 204
        save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_save_shows_the_refusal(self, ui_client):
        ui_client.cookies.update(_authed())
        with patch("ui.api_client.get_taxes", new=AsyncMock(return_value=[{"name": "A"}])), \
                patch("ui.api_client.patch_taxes", new=AsyncMock(side_effect=APIError(409, "Tax A is in use"))):
            resp = await ui_client.delete("/settings/taxes/0")
        assert (resp.status_code, resp.text) == (409, "Tax A is in use")

    @pytest.mark.asyncio
    async def test_signed_out_goes_to_sign_in(self, ui_client):
        save = AsyncMock(return_value=None)
        with patch("ui.api_client.patch_taxes", new=save):
            resp = await ui_client.delete("/settings/taxes/0")
        assert resp.status_code == 302 and resp.headers["location"].startswith("/login")
        save.assert_not_awaited()


class TestColumnSetupSave:
    """POST /column-prefs: the page's column setup goes to the user's one server copy."""

    @pytest.mark.asyncio
    async def test_the_layout_is_saved_as_sent(self, ui_client):
        ui_client.cookies.update(_authed())
        save = AsyncMock(return_value={"ok": True})
        body = {"inventory": {"vis": {"sku": False}}, "contacts": None}
        with patch("ui.api_client.patch_column_prefs", new=save):
            resp = await ui_client.post("/column-prefs", json=body)
        assert resp.status_code == 204
        assert save.await_args.args[1] == body

    @pytest.mark.asyncio
    # application/json is refused by the framework's body parser; any other type reaches the route's own check
    @pytest.mark.parametrize("ctype", ["application/json", "text/plain"])
    async def test_a_body_that_is_not_json_is_refused_unsaved(self, ui_client, ctype):
        ui_client.cookies.update(_authed())
        save = AsyncMock()
        with patch("ui.api_client.patch_column_prefs", new=save):
            resp = await ui_client.post("/column-prefs", content=b"not json", headers={"content-type": ctype})
        assert resp.status_code == 400
        save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_layout_answers_with_the_refusal(self, ui_client):
        ui_client.cookies.update(_authed())
        with patch("ui.api_client.patch_column_prefs", new=AsyncMock(side_effect=APIError(422, "Unknown column setting"))):
            resp = await ui_client.post("/column-prefs", json={"inventory": {"colour": "red"}})
        assert (resp.status_code, resp.text) == (422, "Unknown column setting")

    @pytest.mark.asyncio
    async def test_signed_out_saves_nothing(self, ui_client):
        save = AsyncMock()
        with patch("ui.api_client.patch_column_prefs", new=save):
            resp = await ui_client.post("/column-prefs", json={"inventory": None})
        assert resp.status_code == 302 and resp.headers["location"].startswith("/login")
        save.assert_not_awaited()


class TestColumnLayoutsRead:
    """api.column_layouts: what a list page renders its columns with."""

    @pytest.mark.asyncio
    async def test_the_saved_layouts_are_returned(self):
        from ui import api_client
        saved = {"inventory": {"vis": {"sku": False}}}
        with patch("ui.api_client.get_column_prefs", new=AsyncMock(return_value=saved)):
            assert await api_client.column_layouts("tok") == saved

    @pytest.mark.asyncio
    async def test_an_unreadable_setup_opens_default_columns(self):
        from ui import api_client
        with patch("ui.api_client.get_column_prefs", new=AsyncMock(side_effect=APIError(503, "down"))):
            assert await api_client.column_layouts("tok") == {}

    @pytest.mark.asyncio
    async def test_an_ended_session_is_raised(self):
        from ui import api_client
        with patch("ui.api_client.get_column_prefs", new=AsyncMock(side_effect=APIError(401, "expired"))):
            with pytest.raises(APIError):
                await api_client.column_layouts("tok")


def test_only_the_move_of_an_older_browser_copy_reads_a_column_setup_from_the_browser():
    """The server's column setup is the one every table shows (GEN-073): no table script reads a
    browser copy (celerp_cols_*, celerp_col_order_*, celerp_col_widths_*, celerp_dline_wpct_*)
    ahead of it. Only celerp-page.js names them, to move an older copy to the server once."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    copy = re.compile(r"celerp_(cols|col_order|col_widths|dline_wpct)_")
    readers = sorted(
        str(p.relative_to(root)) for base in ("ui", "default_modules", "celerp") for p in (root / base).rglob("*")
        if p.suffix in (".py", ".js", ".html") and "__pycache__" not in p.parts and copy.search(p.read_text(errors="ignore")))
    assert readers == ["ui/static/celerp-page.js"]
